# enterprise-cache-archive Specification

## Purpose

定义 MemoHub v1.0 企业级同核可插拔热缓存与分布式互斥锁、主体信封密钥管理（`subject_keys`）以及基于 S3/MinIO/COS 兼容协议的 `AES-256-GCM` 密文冷归档与 L2 透明解密回填能力，确保 Personal 模式保持单进程零外置依赖，Team/Infra 模式具备跨副本一致性与低成本冷热分层。

## ADDED Requirements

### Requirement: 同核可插拔 Redis 热缓存与分布式互斥锁
系统 SHALL 提供可插拔热缓存与分布式锁：默认（`MEMOHUB_ENABLE_REDIS=false`）采用零外置依赖进程内有界 TTL 缓存与协程锁且不强制导入 `redis`；开启 `MEMOHUB_ENABLE_REDIS=true` 时 MUST 连接合法 `MEMOHUB_REDIS_URL`，若配置缺失、协议非法或驱动不可用 MUST 抛 `ConfigurationError` 快速失败。画像热缓存键 MUST 绑定 `(tenant_id, space_id, subject_id, caller_scope)` 仅缓存经 SQL ACL 授权结果，并在画像、ACL、空间配置、审批或主体擦除变更时主动精准失效；Redis 分布式锁 MUST 使用唯一持有者令牌原子加锁（`SET NX PX`）与 Lua 比对释放。

#### Scenario: 开启 Redis 但缺少或配置非法 URL 时快速失败
- **WHEN** 配置 `MEMOHUB_ENABLE_REDIS=true` 且 `MEMOHUB_REDIS_URL=""` 或 `http://invalid` 初始化引擎或缓存后端
- **THEN** 系统 MUST 立即抛出 `ConfigurationError`，绝不静默降级至内存缓存

#### Scenario: 画像热缓存命中加速且更新与擦除后立即精准失效
- **WHEN** 同一合法调用者连续读取 `get_profile` 命中热缓存，随后执行 `update_profile` 或 `erase_subject` 再次读取
- **THEN** 第二次读取命中缓存返回一致画像，而更新或擦除后旧缓存键 MUST 立即失效并返回最新画像或空画像，且同租户 `admin` 或跨租户用户绝不可通过缓存读取他人个人私有画像

#### Scenario: 分布式锁令牌隔离防止跨持有者误释放
- **WHEN** 持有者 A 获取分布式锁后锁超时释放并被持有者 B 重新获取，随后持有者 A 尝试释放该锁
- **THEN** 持有者 A 的释放操作 MUST 不删除持有者 B 当前持有的锁，而持有者 B 自身释放后锁正常解除

### Requirement: 主体信封加密与零明文 PII 密钥持久化
系统 SHALL 支持 `local`（本地 32 字节主密钥 `AES-256-GCM`）与 `http`（HTTPS/回环鉴权远程 KMS）两种信封密钥提供方，为每个 `(tenant_id, subject_id)` 按需签发独立 256-bit `DEK`。`subject_keys` 表 MUST 仅持久化域隔离哈希 `subject_id_hash`、包裹密文 `wrapped_dek`、`dek_nonce` 与状态（`active`/`destroyed`），严禁存储明文 `subject_id` 或明文 `DEK`，且包裹 AAD MUST 绑定 `tenant_id`、`subject_id_hash` 与 `key_id`。开启归档而 KMS 配置缺失或非法时 MUST 抛 `ConfigurationError`；销毁后旧 `key_id` MUST 永久不可解包，后续新归档 MUST 轮换新 `key_id`。

#### Scenario: 主体信封密钥绑定租户 AAD 防跨租户密文移植与销毁后轮换
- **WHEN** 为 `tenant_a` 的 `alice` 生成 `DEK` 加密数据，尝试以 `tenant_b` 上下文解包同一密文，以及在销毁 `alice` 原密钥后重新为 `alice` 归档新源
- **THEN** 跨租户解包 MUST 因 AAD 校验失败报错拒绝；原销毁 `key_id` 对应旧密文 MUST 永久无法解密，而新归档源获得全新 `key_id` 正常加解密

### Requirement: S3/MinIO/COS 兼容 AES-256-GCM 密文冷归档与透明回填
开启 `MEMOHUB_ENABLE_ARCHIVE=true` 时，系统 MUST 以 AWS Signature V4 连接 S3 兼容存储（缺配置抛 `ConfigurationError`）。`POST /v1/spaces/{space_id}/archive` MUST 仅允许空间 `owner` 或 `admin` 执行（否则返 HTTP `403`），将已抽完的 L0 源以主体 `DEK` + 租户/空间/源 AAD 做 `AES-256-GCM` 加密上传，事务写入 `cold_archive_blobs` 并把 `memory_sources.content` 置为 `[ARCHIVED:{source_id}]`（保持 `content_hash` 幂等不变）。授权 L2 / `refs` / Personal `.md` / `reflect` 读取 MUST 校验哈希与 GCM 标签后透明还原明文。

#### Scenario: L0 源加密归档至 S3 后 DB 瘦身、L0 幂等保留且 L2 溯源与 Reflect 透明回填原文
- **WHEN** 空间管理员触发 `POST /v1/spaces/{space_id}/archive` 将已完成批抽的 L0 源归档至对象存储，随后验证 DB 内 `memory_sources.content`、重复提交同内容 `retain()` 幂等性，并调用 `provenance`、`uri/read?tier=L2` 与 `reflect(max_hops=3)`
- **THEN** 对象存储中仅存不可读的 `AES-256-GCM` 密文、DB `memory_sources.content` 缩减为 `[ARCHIVED:{source_id}]`、重复 `retain()` 仍命中 `deduplicated=True`，且所有授权 L2/Reflect 读取均透明返回与归档前字节级一致的原始脱敏正文

#### Scenario: 非管理员触发空间冷归档被 403 拒绝且密文篡改被完整性校验拦截
- **WHEN** 普通成员请求 `POST /v1/spaces/{space_id}/archive`，或管理员归档后对象存储中的密文字节被篡改再读取 L2 溯源
- **THEN** 普通成员请求 MUST 返回 HTTP `403`，篡改密文回填 MUST 因哈希/GCM 校验失败报错而绝不返回损坏明文
