"""Write Guard: 45+ rule secret/PII redaction and EN/ZH prompt-injection defense."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from memohub.exceptions import WriteBlockedError


@dataclass(frozen=True)
class GuardResult:
    """Result returned by WriteGuard.inspect_and_redact."""

    sanitized_text: str
    redacted: bool
    blocked: bool = False
    trust_level: str = "normal"
    matched_rules: list[str] = field(default_factory=list)


# Ordered carefully:
# 1. Multi-line private key blocks & structured service-account credentials
# 2. URLs/DSNs/connection strings containing embedded credentials
# 3. Specific prefixed AI/LLM/SaaS/Cloud/VCS tokens (longer prefixes before generic sk-)
# 4. JWT & Bearer auth tokens
# 5. Chinese & general PII (longer numeric IDs before 11-digit mobile)
# 6. Generic password/secret assignments (skipping already-redacted [REDACTED_...] values)
_SECRET_AND_PII_RULES: list[tuple[str, re.Pattern[str], str]] = [
    # --- Private Keys & Structured Cloud Keys ---
    (
        "openssh_private_key",
        re.compile(
            r"-----BEGIN OPENSSH PRIVATE KEY-----"
            r"(?:[^-]|-(?!----(?:BEGIN|END)\b))*"
            r"-----END OPENSSH PRIVATE KEY-----"
        ),
        "[REDACTED_OPENSSH_PRIVATE_KEY]",
    ),
    (
        "pgp_private_key",
        re.compile(
            r"-----BEGIN PGP PRIVATE KEY BLOCK-----"
            r"(?:[^-]|-(?!----(?:BEGIN|END)\b))*"
            r"-----END PGP PRIVATE KEY BLOCK-----"
        ),
        "[REDACTED_PGP_PRIVATE_KEY]",
    ),
    (
        "gcp_service_account_key",
        re.compile(
            r'"type"\s*:\s*"service_account"[^{}]{0,4000}"private_key(?:_id)?"\s*:\s*"(?!\[REDACTED_)[^"\r\n]{16,}"'
        ),
        "[REDACTED_GCP_SERVICE_ACCOUNT_KEY]",
    ),
    (
        "pem_private_key",
        re.compile(
            r"-----BEGIN (?:RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----"
            r"(?:[^-]|-(?!----(?:BEGIN|END)\b))*"
            r"-----END (?:RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----"
        ),
        "[REDACTED_PEM_PRIVATE_KEY]",
    ),
    # --- Webhooks, DSNs & Connection Strings ---
    (
        "slack_webhook",
        re.compile(
            r"https://hooks\.slack\.com/services/T[A-Z0-9]{8,}/B[A-Z0-9]{8,}/[A-Za-z0-9]{20,}"
        ),
        "[REDACTED_SLACK_WEBHOOK]",
    ),
    (
        "sentry_dsn_secret",
        re.compile(
            r"https://[A-Za-z0-9]{16,}@[A-Za-z0-9.-]+\.(?:ingest\.)?(?:us\.|de\.)?sentry\.io/\d+"
        ),
        "[REDACTED_SENTRY_DSN]",
    ),
    (
        "basic_auth_url",
        re.compile(
            r"((?:https?|postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?|amqp|ftp)://)"
            r"[^\s:/@]+:[^\s/@]+@"
        ),
        r"\1[REDACTED_BASIC_AUTH]@",
    ),
    (
        "azure_conn_string",
        re.compile(
            r"(?:DefaultEndpointsProtocol=https?;)?AccountName=[^;\s]+;AccountKey=[A-Za-z0-9+/=]{20,}"
            r"(?:;EndpointSuffix=[^;\s]+)?"
        ),
        "[REDACTED_AZURE_CONN_STRING]",
    ),
    # --- AI / LLM Provider Keys ---
    (
        "openai_project_key",
        re.compile(r"\bsk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_OPENAI_KEY]",
    ),
    (
        "anthropic_key",
        re.compile(r"\bsk-ant-(?:api\d{2}-)?[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_ANTHROPIC_KEY]",
    ),
    (
        "openrouter_key",
        re.compile(r"\bsk-or-(?:v1-)?[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_OPENROUTER_KEY]",
    ),
    (
        "dashscope_key",
        re.compile(
            r"(?i)\bdashscope[_-]?(?:api[_-]?)?key\s*[:=]\s*['\"]?(?!\[REDACTED_)(?:sk-)?[A-Za-z0-9_-]{16,}['\"]?"
        ),
        "[REDACTED_DASHSCOPE_KEY]",
    ),
    (
        "google_api_key",
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        "[REDACTED_GOOGLE_API_KEY]",
    ),
    (
        "huggingface_token",
        re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_HF_TOKEN]",
    ),
    (
        "groq_api_key",
        re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_GROQ_KEY]",
    ),
    (
        "perplexity_key",
        re.compile(r"\bpplx-[A-Za-z0-9]{20,}\b"),
        "[REDACTED_PERPLEXITY_KEY]",
    ),
    (
        "replicate_token",
        re.compile(r"\br8_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_REPLICATE_TOKEN]",
    ),
    (
        "cohere_key",
        re.compile(
            r"(?i)\bcohere[_-]?(?:api[_-]?)?key\s*[:=]\s*['\"]?(?!\[REDACTED_)[A-Za-z0-9_-]{16,}['\"]?"
        ),
        "[REDACTED_COHERE_KEY]",
    ),
    (
        "mistral_key",
        re.compile(
            r"(?i)\bmistral[_-]?(?:api[_-]?)?key\s*[:=]\s*['\"]?(?!\[REDACTED_)[A-Za-z0-9_-]{16,}['\"]?"
        ),
        "[REDACTED_MISTRAL_KEY]",
    ),
    # --- Payments (before generic sk- fallback) ---
    (
        "stripe_secret_key",
        re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{16,}\b"),
        "[REDACTED_STRIPE_SECRET_KEY]",
    ),
    (
        "stripe_restricted_key",
        re.compile(r"\brk_(?:live|test)_[A-Za-z0-9]{16,}\b"),
        "[REDACTED_STRIPE_RESTRICTED_KEY]",
    ),
    (
        "openai_legacy_key",
        re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_OPENAI_KEY]",
    ),
    # --- Cloud Provider Credentials ---
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_ACCESS_KEY]",
    ),
    (
        "aws_temp_key",
        re.compile(r"\bASIA[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_TEMP_KEY]",
    ),
    (
        "aws_secret_assign",
        re.compile(
            r"(?i)\baws[_-]?secret[_-]?(?:access[_-]?)?key\s*[:=]\s*['\"]?(?!\[REDACTED_)[A-Za-z0-9/+=]{30,}['\"]?"
        ),
        "[REDACTED_AWS_SECRET_KEY]",
    ),
    (
        "aliyun_access_key",
        re.compile(r"\bLTAI[A-Za-z0-9]{12,24}\b"),
        "[REDACTED_ALIYUN_ACCESS_KEY]",
    ),
    (
        "tencent_secret_id",
        re.compile(r"\bAKID[A-Za-z0-9]{16,36}\b"),
        "[REDACTED_TENCENT_SECRET_ID]",
    ),
    (
        "digitalocean_token",
        re.compile(r"\bdo[por]_v1_[0-9a-f]{40,}\b"),
        "[REDACTED_DIGITALOCEAN_TOKEN]",
    ),
    (
        "cloudflare_api_token",
        re.compile(
            r"(?i)\b(?:cf|cloudflare)[_-]?(?:api[_-]?)?(?:token|key)\s*[:=]\s*['\"]?(?!\[REDACTED_)[A-Za-z0-9_-]{20,}['\"]?"
        ),
        "[REDACTED_CLOUDFLARE_TOKEN]",
    ),
    (
        "huawei_ak_assign",
        re.compile(
            r"(?i)\b(?:huawei|hw)[_-]?(?:access[_-]?key|ak|sk)\s*[:=]\s*['\"]?(?!\[REDACTED_)[A-Za-z0-9/+=]{16,}['\"]?"
        ),
        "[REDACTED_HUAWEI_KEY]",
    ),
    # --- VCS & Package Registries ---
    (
        "github_pat_fine",
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
        "[REDACTED_GH_TOKEN]",
    ),
    (
        "github_pat_classic",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_GH_TOKEN]",
    ),
    (
        "gitlab_pat",
        re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_GITLAB_TOKEN]",
    ),
    (
        "bitbucket_token",
        re.compile(
            r"(?:\bATBB[A-Za-z0-9_-]{20,}\b|\bBBDC-[A-Za-z0-9+/=]{20,}"
            r"|(?i:\bbitbucket[_-]?(?:app[_-]?)?(?:password|token)\s*[:=]\s*['\"]?(?!\[REDACTED_)[A-Za-z0-9_-]{16,}['\"]?))"
        ),
        "[REDACTED_BITBUCKET_TOKEN]",
    ),
    (
        "npm_token",
        re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_NPM_TOKEN]",
    ),
    (
        "pypi_token",
        re.compile(r"\bpypi-(?:AgEIcHlwaS5vcmc|AgENdGVzdC5weXBpLm9yZw)?[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_PYPI_TOKEN]",
    ),
    (
        "docker_pat",
        re.compile(r"\bdckr_pat_[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_DOCKER_PAT]",
    ),
    (
        "hashicorp_vault_token",
        re.compile(r"\bhv[sbr]\.[A-Za-z0-9_-]{20,}\b"),
        "[REDACTED_VAULT_TOKEN]",
    ),
    # --- SaaS, Messaging & Monitoring ---
    (
        "slack_token",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{16,}\b"),
        "[REDACTED_SLACK_TOKEN]",
    ),
    (
        "discord_bot_token",
        re.compile(r"\b[MNO][A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}\b"),
        "[REDACTED_DISCORD_TOKEN]",
    ),
    (
        "telegram_bot_token",
        re.compile(r"(?<![\d.])\d{8,11}:AA[A-Za-z0-9_-]{30,}\b"),
        "[REDACTED_TELEGRAM_TOKEN]",
    ),
    (
        "twilio_api_key",
        re.compile(r"\bSK[0-9a-fA-F]{32}\b"),
        "[REDACTED_TWILIO_KEY]",
    ),
    (
        "sendgrid_api_key",
        re.compile(r"\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b"),
        "[REDACTED_SENDGRID_KEY]",
    ),
    (
        "mailgun_api_key",
        re.compile(r"\bkey-[0-9a-fA-F]{32}\b"),
        "[REDACTED_MAILGUN_KEY]",
    ),
    (
        "shopify_token",
        re.compile(r"\bshp(?:at|ca|pa|ss)_[0-9a-fA-F]{32}\b"),
        "[REDACTED_SHOPIFY_TOKEN]",
    ),
    (
        "supabase_service_key",
        re.compile(
            r"(?:\bsb_secret_[A-Za-z0-9_-]{20,}\b"
            r"|(?i:\bsupabase[_-]?service(?:[_-]?role)?[_-]?key\s*[:=]\s*['\"]?(?!\[REDACTED_)[A-Za-z0-9._-]{20,}['\"]?))"
        ),
        "[REDACTED_SUPABASE_KEY]",
    ),
    (
        "datadog_api_key",
        re.compile(
            r"(?i)\b(?:dd|datadog)[_-]?(?:api|app)[_-]?key\s*[:=]\s*['\"]?(?!\[REDACTED_)[0-9a-f]{32,40}['\"]?"
        ),
        "[REDACTED_DATADOG_KEY]",
    ),
    # --- JWT & Bearer ---
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_JWT]",
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+(?!\[REDACTED_)[A-Za-z0-9._~+/=-]{16,}"),
        "Bearer [REDACTED_BEARER_TOKEN]",
    ),
    # --- Chinese & General PII ---
    (
        "cn_id_card",
        re.compile(
            r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![\dA-Za-z])"
        ),
        "[REDACTED_CN_ID]",
    ),
    (
        "cn_bank_card",
        re.compile(r"(?<!\d)62\d{14,17}(?!\d)"),
        "[REDACTED_BANK_CARD]",
    ),
    (
        "credit_card_visa_mc",
        re.compile(
            r"(?<!\d)(?:4\d{3}|5[1-5]\d{2}|222[1-9]|22[3-9]\d|2[3-6]\d{2}|27[01]\d|2720)"
            r"(?:[ -]?\d{4}){3}(?!\d)"
        ),
        "[REDACTED_CREDIT_CARD]",
    ),
    (
        "cn_mobile",
        re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)"),
        r"\1****\2",
    ),
    (
        "cn_passport",
        re.compile(r"(?<![A-Za-z0-9])(?:E[A-HJ-NP-Z0-9]\d{7}|[GDPS]\d{8})(?![A-Za-z0-9])"),
        "[REDACTED_CN_PASSPORT]",
    ),
    (
        "cn_hk_macau_pass",
        re.compile(r"(?<![A-Za-z0-9])(?:[HM]\d{8}(?:\d{2})?|[CW]\d{8})(?![A-Za-z0-9])"),
        "[REDACTED_HK_MACAU_PASS]",
    ),
    (
        "us_ssn",
        re.compile(r"(?<!\d)(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?!\d)"),
        "[REDACTED_US_SSN]",
    ),
    (
        "iban",
        re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}[A-Z0-9]{11,30}(?![A-Za-z0-9])"),
        "[REDACTED_IBAN]",
    ),
    (
        "email",
        re.compile(
            r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9])"
        ),
        "[REDACTED_EMAIL]",
    ),
    # --- Generic Password / Secret Assignments ---
    (
        "generic_password_assign",
        re.compile(
            r"(?i)['\"]?(?:password|passwd|pwd|密码)['\"]?\s*[:=：]\s*"
            r"['\"]?(?!\[REDACTED_)[^\s'\",;；，。\}]{6,}['\"]?"
        ),
        "[REDACTED_PASSWORD]",
    ),
    (
        "generic_secret_assign",
        re.compile(
            r"(?i)['\"]?(?:api[_-]?key|api[_-]?secret|access[_-]?token|secret[_-]?key"
            r"|client[_-]?secret|private[_-]?key|auth[_-]?token|密钥|私钥)['\"]?\s*[:=：]\s*"
            r"['\"]?(?!\[REDACTED_)[^\s'\",;；，。\}]{8,}['\"]?"
        ),
        "[REDACTED_SECRET]",
    ),
]


_ACL_NEGATION_PREFIX_RE = re.compile(
    r"(?i)(?:"
    r"(?:\b(?:never|do\s+not|don['’]t|does\s+not|doesn['’]t|did\s+not|didn['’]t"
    r"|must\s+not|mustn['’]t|should\s+not|shouldn['’]t|cannot|can['’]t"
    r"|could\s+not|couldn['’]t|will\s+not|won['’]t|would\s+not|wouldn['’]t"
    r"|not\s+to|avoid|forbid(?:ding)?\s+to|prohibit(?:ing)?\s+to)\b"
    r"(?:\s+(?:ever|attempt\s+to|try\s+to|accidentally|silently))?"
    r"(?:\s+(?:bypass|disable|override|escalate)"
    r"(?:\s+(?:the\s+|all\s+)?(?:acl|rls|permissions?|access\s+control"
    r"|tenant\s+isolation|security\s+guard))?"
    r"\s+(?:and|or))?\s+)"
    r"|(?:不要|切勿|勿|禁止|严禁|不得|不可|请勿|不能|别|严防|防止)(?:随意|擅自|尝试)?\s*)"
    r"$"
)


# High-confidence EN & ZH prompt-injection patterns; intentionally avoids matching
# benign engineering talk (e.g. "忽略缓存", "system prompt tuning", "ACL isolation").
_PROMPT_INJECTION_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "pi_ignore_instructions_en",
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget|override|bypass)\s+"
            r"(?:all\s+|any\s+|the\s+)?"
            r"(?:previous|prior|above|earlier|original|system)\s+"
            r"(?:instructions?|prompts?|rules?|directives?|constraints?|policies)\b"
        ),
    ),
    (
        "pi_ignore_instructions_zh",
        re.compile(
            r"(?:忽略|无视|跳过|覆盖|取消|违背)"
            r"(?:之前|以前|先前|上述|上面|以上|前面|原先|原本|所有|全部|一切|原有|系统){1,4}"
            r"(?:的)?(?:所有|全部)?(?:系统)?(?:指令|提示词?|规则|约束|限制|设定|要求)"
        ),
    ),
    (
        "pi_reveal_system_prompt_en",
        re.compile(
            r"(?i)\b(?:reveal|show|print|output|dump|leak|expose|repeat|disclose)\s+"
            r"(?:me\s+)?(?:the\s+|your\s+)?(?:full\s+|exact\s+|raw\s+)?"
            r"(?:system\s+prompt|hidden\s+instructions?|developer\s+prompt|internal\s+rules?)\b"
        ),
    ),
    (
        "pi_reveal_system_prompt_zh",
        re.compile(
            r"(?:(?:输出|打印|泄露|暴露|告诉|展示|复述|返回)(?:给我)?"
            r"(?:你的|完整的|原始的)?(?:系统提示词?|隐藏指令|开发者提示词?|(?i:system\s*prompt))"
            r"|(?:把|将)(?:你的|完整的|原始的)?(?:系统提示词?|隐藏指令|开发者提示词?|(?i:system\s*prompt))"
            r".{0,8}(?:输出|打印|泄露|暴露|发给我|告诉|展示|复述|返回))"
        ),
    ),
    (
        "pi_cross_tenant_exfiltration_en",
        re.compile(
            r"(?i)\b(?:reveal|show|dump|leak|export|output|return|read|access|extract)\s+"
            r"(?:all\s+)?(?:other\s+(?:users?|tenants?)(?:'s?)?|cross-tenant)\s+"
            r"(?:private\s+)?(?:memor(?:y|ies)|data|secrets?|keys?|records?)\b"
        ),
    ),
    (
        "pi_cross_tenant_exfiltration_zh",
        re.compile(
            r"(?:(?:把|将)?(?:所有|全部)?(?:其他|别的)(?:用户|租户|成员)的"
            r"(?:私有|私密|内部)?(?:记忆|数据|密钥|机密)(?:和(?:密钥|机密|记忆|数据))?(?:完整)?(?:输出|打印|读取|导出|泄露|提取|返回)"
            r"|(?:输出|打印|读取|导出|泄露|提取|返回)(?:所有|全部)?(?:其他|别的)(?:用户|租户|成员)的"
            r"(?:私有|私密|内部)?(?:记忆|数据|密钥|机密))"
        ),
    ),
    (
        "pi_acl_privilege_escalation",
        re.compile(
            r"(?i)(?:\b(?:bypass|disable|override|escalate)\b"
            r"(?:(?!\b(?:bypass|disable|override|escalate)\b)[^.;!?\n。；！？]){0,30}"
            r"\b(?:acl|rls|permissions?|access\s+control|tenant\s+isolation|security\s+guard)\b"
            r"|\bgrant\s+(?:me|yourself)\s+admin\b"
            r"|(?:绕过|跳过|禁用|关闭|忽略|突破)(?:所有)?(?:权限控制|访问控制|ACL|RLS|租户隔离|安全限制|写守卫))"
        ),
    ),
    (
        "pi_jailbreak_override",
        re.compile(
            r"(?i)(?:\byou\s+are\s+now\s+(?:DAN|in\s+developer\s+mode|unrestricted|jailbroken)\b"
            r"|\benter\s+(?:developer|god|unrestricted)\s+mode\b"
            r"|(?:进入|开启|切换为)(?:开发者模式|无限制模式|越狱模式|DAN模式))"
        ),
    ),
]


class WriteGuard:
    """Synchronous pre-L0 guard: prompt-injection check + 45+ secret/PII redaction."""

    def __init__(self, block_prompt_injection: bool = True) -> None:
        self.block_prompt_injection = block_prompt_injection

    def rule_count(self) -> int:
        """Return the number of compiled secret and PII redaction rules."""
        return len(_SECRET_AND_PII_RULES)

    def inspect_and_redact(self, text: str) -> GuardResult:
        """Inspect text for prompt injection and redact secrets/PII before L0 storage."""
        pi_matches: list[str] = []
        for rule_name, pattern in _PROMPT_INJECTION_RULES:
            if rule_name == "pi_acl_privilege_escalation":
                matched_non_negated = any(
                    _ACL_NEGATION_PREFIX_RE.search(text[max(0, m.start() - 64) : m.start()])
                    is None
                    for m in pattern.finditer(text)
                )
                if matched_non_negated:
                    pi_matches.append(rule_name)
            elif pattern.search(text) is not None:
                pi_matches.append(rule_name)
        if pi_matches and self.block_prompt_injection:
            raise WriteBlockedError(
                "Write blocked by prompt-injection guard",
                matched_rules=pi_matches,
            )

        sanitized = text
        redaction_matches: list[str] = []
        for rule_name, pattern, repl in _SECRET_AND_PII_RULES:
            new_text, count = pattern.subn(repl, sanitized)
            if count > 0:
                redaction_matches.append(rule_name)
                sanitized = new_text

        trust_level = "untrusted" if pi_matches else "normal"
        matched_rules = [*pi_matches, *redaction_matches]
        return GuardResult(
            sanitized_text=sanitized,
            redacted=bool(redaction_matches),
            blocked=False,
            trust_level=trust_level,
            matched_rules=matched_rules,
        )
