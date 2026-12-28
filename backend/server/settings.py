from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import find_dotenv, load_dotenv

load_dotenv(find_dotenv(usecwd=False))


def _parse_csv_env(name: str, default: str) -> list[str]:
    raw = os.getenv(name, default)
    items = [part.strip() for part in raw.split(",") if part.strip()]
    return items or [default]


GROQ_BASE_URL = "https://api.groq.com/openai/v1"


def _transcription_config(env) -> tuple[str, str, str]:
    """(api_key, base_url, model) da transcrição. TRANSCRIPTION_* manda; senão GROQ_API_KEY
    liga o Groq (URL + whisper-large-v3-turbo); senão OPENAI_API_KEY com whisper-1."""
    explicit = env.get("TRANSCRIPTION_API_KEY", "")
    groq = not explicit and bool(env.get("GROQ_API_KEY"))
    key = explicit or env.get("GROQ_API_KEY") or env.get("OPENAI_API_KEY", "")
    base_url = env.get("TRANSCRIPTION_BASE_URL") or (GROQ_BASE_URL if groq else "")
    model = env.get("TRANSCRIPTION_MODEL") or ("whisper-large-v3-turbo" if groq else "whisper-1")
    return key, base_url, model


@dataclass(frozen=True)
class Settings:
    app_name: str = os.getenv("XIAOLEE_APP_NAME", "XiaoLee Core API")
    app_version: str = os.getenv("XIAOLEE_APP_VERSION", "2.0.0-mvp")
    environment: str = os.getenv("XIAOLEE_ENV", "dev")

    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

    # ── LLM provider / Claude (engine agêntica) ──────────────────────────────────
    # LLM_PROVIDER=anthropic ativa o loop agêntico Claude no OrchestrationService.
    llm_provider: str = os.getenv("LLM_PROVIDER", "gemini")
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    anthropic_model: str = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")

    # Quem escolhe os cortes do Clipper (`clipper.ask_model`): "anthropic" (padrão, o de produção) ou
    # "groq" — SÓ para testes locais sem custo: plano grátis, escolha pior que a do Claude, e o limite de
    # 8K tokens/min do plano grátis não comporta a transcrição de um vídeo de ~1 h.
    highlights_provider: str = os.getenv("HIGHLIGHTS_PROVIDER", "anthropic")
    groq_api_key: str = os.getenv("GROQ_API_KEY", "")
    groq_highlights_model: str = os.getenv("GROQ_HIGHLIGHTS_MODEL", "openai/gpt-oss-120b")

    solana_rpc_url: str = os.getenv("SOLANA_RPC_URL", "https://api.devnet.solana.com")
    solana_cluster: str = os.getenv("SOLANA_CLUSTER", "devnet")
    jupiter_quote_url: str = os.getenv(
        "JUPITER_QUOTE_URL", "https://quote-api.jup.ag/v6/quote"
    )
    jupiter_swap_url: str = os.getenv(
        "JUPITER_SWAP_URL", "https://quote-api.jup.ag/v6/swap"
    )

    telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    telegram_bot_name: str = os.getenv("TELEGRAM_BOT_NAME", "")
    telegram_webhook_secret: str = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    # Set TELEGRAM_POLLER_ENABLED=false on Railway to disable long-polling there
    # and let only the local Docker instance own the bot session.
    telegram_poller_enabled: bool = os.getenv("TELEGRAM_POLLER_ENABLED", "true").lower() not in ("false", "0", "no")
    x_webhook_secret: str = os.getenv("X_WEBHOOK_SECRET", "")
    x_bearer_token: str = os.getenv("X_BEARER_TOKEN", "")
    x_dm_api_base_url: str = os.getenv("X_DM_API_BASE_URL", "https://api.x.com")
    # Publicação nas redes do creator (server/social_routes.py). Desligado = rotas respondem 404.
    social_tools_enabled: bool = os.getenv("SOCIAL_TOOLS_ENABLED", "false").lower() in ("true", "1", "yes")
    social_max_posts_per_day: int = int(os.getenv("SOCIAL_MAX_POSTS_PER_DAY", "10"))
    # Radar de tendências (server/radar_chat_tools.py): Grok com busca no X. Desligado ou sem chave = o chat não ganha a tool.
    radar_tools_enabled: bool = os.getenv("RADAR_TOOLS_ENABLED", "false").lower() in ("true", "1", "yes")
    xai_api_key: str = os.getenv("XAI_API_KEY", "")
    xai_model: str = os.getenv("XAI_MODEL", "grok-4.7")
    # Cartões de perguntas no chat (server/ask_chat_tools.py). Desligado = a Xiaolee pergunta em texto, como sempre.
    ask_cards_enabled: bool = os.getenv("ASK_CARDS_ENABLED", "false").lower() in ("true", "1", "yes")
    radar_max_runs_per_day: int = int(os.getenv("RADAR_MAX_RUNS_PER_DAY", "7"))
    # Disjuntor da casa: gasto estimado do radar (Grok + Claude) por dia, somando todos os creators. 0 = sem teto.
    radar_daily_usd_cap: float = float(os.getenv("RADAR_DAILY_USD_CAP", "20"))
    # X (OAuth 2.0 PKCE, app público: só Client ID, sem secret). Teto mensal por creator = custo da casa limitado.
    x_oauth_client_id: str = os.getenv("X_OAUTH_CLIENT_ID", "")
    x_oauth_redirect: str = os.getenv("X_OAUTH_REDIRECT", "xiaolee://social/x")
    social_x_max_posts_per_month: int = int(os.getenv("SOCIAL_X_MAX_POSTS_PER_MONTH", "60"))
    inbound_rate_limit_per_minute: int = int(os.getenv("INBOUND_RATE_LIMIT_PER_MINUTE", "60"))

    # ── Guardas de criação de campanha ───────────────────────────────────────
    # Tetos por campanha (USDC) e participantes; o criador precisa ter o pool em
    # carteira (Arc) quando `campaign_require_funds`. Ajustáveis por env sem deploy de código.
    # Pool e recompensa: 0 = sem teto (o limite real é o saldo do criador na Arc).
    campaign_max_pool_usdc: float = float(os.getenv("CAMPAIGN_MAX_POOL_USDC", "0"))
    campaign_max_reward_usdc: float = float(os.getenv("CAMPAIGN_MAX_REWARD_USDC", "0"))
    campaign_max_participants: int = int(os.getenv("CAMPAIGN_MAX_PARTICIPANTS", "10000"))
    campaign_allowed_tokens: str = os.getenv("CAMPAIGN_ALLOWED_TOKENS", "USDC")
    # Só com ARC_SANDBOX=false: lista (handle ou twitter_user_id, separados por vírgula) de quem pode criar.
    # Vazia = sem restrição; na mainnet, preencher no canário.
    # Campanhas de PONTOS (sem dinheiro): só quem está aqui cria. Lista de ids de usuário (o `twitter_user_id` verificado no
    # login, ex.: privy_did:privy:...), não de carteiras: o endereço de uma carteira é público e `/auth/wallet` não exige
    # assinatura, então quem o vinculasse à própria conta passaria por dono.
    campaign_points_admins: str = os.getenv("CAMPAIGN_POINTS_ADMINS", "")
    campaign_creator_allowlist: str = os.getenv("CAMPAIGN_CREATOR_ALLOWLIST", "")
    # Pagamentos de campanha (só valem com ARC_SANDBOX=false): kill switch e teto diário global em USDC.
    payouts_enabled: bool = os.getenv("PAYOUTS_ENABLED", "true").lower() == "true"
    payout_daily_budget_usdc: float = float(os.getenv("PAYOUT_DAILY_BUDGET_USDC", "20"))
    # ── On/off-ramp (server/onoff.py): tudo desligado até o piloto ─────────────
    # Kill switches por direção; allowlist (handle ou id, vírgula) vazia = sem restrição, mas só vale com ONOFF_ENABLED.
    onoff_enabled: bool = os.getenv("ONOFF_ENABLED", "false").lower() == "true"
    onoff_deposit_enabled: bool = os.getenv("ONOFF_DEPOSIT_ENABLED", "true").lower() == "true"
    onoff_withdraw_enabled: bool = os.getenv("ONOFF_WITHDRAW_ENABLED", "true").lower() == "true"
    onoff_allowlist: str = os.getenv("ONOFF_ALLOWLIST", "")
    # Tetos em USDC (1 USDC ~ 1 USD): por operação, por 24h e por 30 dias, por usuário e por direção.
    onoff_max_tx_usdc: float = float(os.getenv("ONOFF_MAX_TX_USDC", "100"))
    onoff_max_day_usdc: float = float(os.getenv("ONOFF_MAX_DAY_USDC", "250"))
    onoff_max_month_usdc: float = float(os.getenv("ONOFF_MAX_MONTH_USDC", "1000"))
    onoff_max_global_day_usdc: float = float(os.getenv("ONOFF_MAX_GLOBAL_DAY_USDC", "2000"))  # todos os usuários, por direção
    # Saque para fiat exige KYC deste nível no provedor que paga; e espera depois de depósito grande (chargeback).
    onoff_withdraw_min_kyc_level: int = int(os.getenv("ONOFF_WITHDRAW_MIN_KYC_LEVEL", "2"))
    onoff_cooldown_hours: int = int(os.getenv("ONOFF_COOLDOWN_HOURS", "24"))
    onoff_cooldown_min_usdc: float = float(os.getenv("ONOFF_COOLDOWN_MIN_USDC", "100"))
    # Provedor de teste (assina webhooks com este segredo). Só entra no registro se houver segredo.
    # Saque entre redes (CCTP + Forwarding Service da Circle). Iris mainnet por padrão; "https://iris-api-sandbox.circle.com" = testnet.
    # TokenMessengerV2 da Arc mainnet: developers.circle.com/cctp/references/contract-addresses.
    onoff_iris_base: str = os.getenv("ONOFF_IRIS_BASE", "https://iris-api.circle.com")
    onoff_arc_token_messenger: str = os.getenv("ONOFF_ARC_TOKEN_MESSENGER", "0x28b5a0e9C621a5BadaA536219b3a228C8168cf5d")
    onoff_forward_fee_tier: str = os.getenv("ONOFF_FORWARD_FEE_TIER", "med")  # low | med | high
    onoff_sandbox_secret: str = os.getenv("ONOFF_SANDBOX_SECRET", "")
    campaign_require_funds: bool = os.getenv("CAMPAIGN_REQUIRE_FUNDS", "true").lower() == "true"

    # Cota diária de mensagens que chegam na LLM (UTC). 0 = sem limite.
    free_daily_messages: int = int(os.getenv("FREE_DAILY_MESSAGES", "25"))   # logado / usuário de bot
    anon_daily_messages: int = int(os.getenv("ANON_DAILY_MESSAGES", "5"))    # sem login, por IP
    llm_global_daily_messages: int = int(os.getenv("LLM_GLOBAL_DAILY_MESSAGES", "0"))  # disjuntor global
    # Quantos proxies confiáveis ficam na frente (Railway = 1): o IP do cliente é o N-ésimo de trás
    # para frente em X-Forwarded-For (o início da lista é forjável). 0 = usa o IP da conexão.
    # Ações de IA fora do chat, por usuário e por dia (UTC); 0 = sem limite. Também contam no disjuntor global acima.
    ai_daily_scripts: int = int(os.getenv("AI_DAILY_SCRIPTS", "20"))
    ai_daily_format_ideas: int = int(os.getenv("AI_DAILY_FORMAT_IDEAS", "20"))
    ai_daily_transcriptions: int = int(os.getenv("AI_DAILY_TRANSCRIPTIONS", "20"))
    ai_daily_clip_runs: int = int(os.getenv("AI_DAILY_CLIP_RUNS", "20"))
    trusted_proxy_hops: int = int(os.getenv("TRUSTED_PROXY_HOPS", "1"))
    cors_allowed_origins: list[str] = None
    cors_allowed_origin_regex: str = ""
    
    helius_api_key: str = os.getenv("HELIUS_API_KEY", "")
    helius_webhook_secret: str = os.getenv("HELIUS_WEBHOOK_SECRET", "")

    # Chave privada do admin do protocolo (base58) para assinar transacoes Anchor.
    solana_admin_keypair_b58: str = os.getenv("SOLANA_ADMIN_KEYPAIR_B58", "")

    # Redis para rate limiting persistente.
    # Se nao definida, o rate limiter usa in-memory (nao persiste entre restarts).
    # Producao: redis://user:pass@host:6379/0  ou  rediss:// para TLS
    redis_url: str = os.getenv("REDIS_URL", "")

    # ── Mídia do Clipper (S4): bucket Cloudflare R2 (compatível com S3) ──────────
    r2_account_id:        str = os.getenv("R2_ACCOUNT_ID",        "")
    r2_access_key_id:     str = os.getenv("R2_ACCESS_KEY_ID",     "")
    r2_secret_access_key: str = os.getenv("R2_SECRET_ACCESS_KEY", "")
    r2_bucket:            str = os.getenv("R2_BUCKET",            "")
    # Opcional: qualquer storage S3-compatível (MinIO local, Backblaze B2...) no lugar do R2.
    r2_endpoint_url:      str = os.getenv("R2_ENDPOINT_URL",      "")
    r2_region:            str = os.getenv("R2_REGION",            "auto")
    media_max_bytes:      int = int(os.getenv("MEDIA_MAX_BYTES", str(2 * 1024**3)))

    # ── Criadores sintéticos (server/synthetic_creators.py) ─────────────────────
    elevenlabs_api_key: str = os.getenv("ELEVENLABS_API_KEY", "")
    fal_key:            str = os.getenv("FAL_KEY", "")
    # Endereço Arc que recebe o USDC dos vídeos. Vazio = feature desligada (503).
    creators_pay_to:    str = os.getenv("CREATORS_PAY_TO", "")
    # SÓ desenvolvimento local: pula o relay do pagamento para quem testa a geração com chaves próprias da fal/ElevenLabs.
    # Ignorado (com erro no log) se XIAOLEE_ENV != "dev"; nunca defina no Railway.
    creators_dev_skip_payment: bool = os.getenv("CREATORS_DEV_SKIP_PAYMENT", "false").lower() in ("true", "1", "yes")
    creators_daily_videos_per_user: int = int(os.getenv("CREATORS_DAILY_VIDEOS_PER_USER", "10"))
    # Prévias do Swap são grátis para o usuário (uns centavos para nós): o teto diário limita o gasto.
    creators_daily_previews_per_user: int = int(os.getenv("CREATORS_DAILY_PREVIEWS_PER_USER", "8"))
    # Dias até apagar o vídeo original e os cortes do bucket (0 = nunca). Uploads que nunca foram concluídos: 2 dias.
    media_retention_days: int = int(os.getenv("MEDIA_RETENTION_DAYS", "30"))
    # Relatório de 30 dias por creator (server/creator_report.py). false = o job não roda (nem chama a IA).
    creator_report_enabled: bool = os.getenv("CREATOR_REPORT_ENABLED", "true").lower() != "false"
    # De quantas em quantas horas o job procura creators que completaram 30 dias. A procura em si é uma consulta
    # barata; o custo (uma chamada à IA) só existe para quem está devido, então isto muda o atraso máximo da
    # entrega, não o gasto.
    creator_report_check_hours: int = max(1, int(os.getenv("CREATOR_REPORT_CHECK_HOURS", "24")))
    # Transcrição: endpoint OpenAI-compatível. GROQ_API_KEY sozinha já configura o Groq (ver _transcription_config).
    transcription_api_key:  str = _transcription_config(os.environ)[0]
    transcription_base_url: str = _transcription_config(os.environ)[1]
    transcription_model:    str = _transcription_config(os.environ)[2]

    # ── Arc / Circle Programmable Wallets (W3S) ──────────────────────────────────
    circle_api_key:       str  = os.getenv("CIRCLE_API_KEY",        "")
    circle_wallet_id:     str  = os.getenv("CIRCLE_WALLET_ID",      "")
    # Entity secret (32 bytes hex) — exigido por TODA transação live (transfer/criar wallet).
    # Cada request envia um entitySecretCiphertext RSA-OAEP fresco gerado a partir dele.
    circle_entity_secret: str  = os.getenv("CIRCLE_ENTITY_SECRET",  "")
    # Nome da blockchain na API Circle: "ETH-SEPOLIA" | "ARC-SEPOLIA" | "BASE-SEPOLIA"
    circle_blockchain:    str  = os.getenv("CIRCLE_BLOCKCHAIN",     "ETH-SEPOLIA")
    # Token ID do USDC na chain — resolvido automaticamente via API se vazio
    circle_usdc_token_id: str  = os.getenv("CIRCLE_USDC_TOKEN_ID",  "")
    arc_sandbox:          bool = os.getenv("ARC_SANDBOX", "true").lower() == "true"

    # ── Arc RPC (Canteen testnet / mainnet) ───────────────────────────────────────
    arc_rpc_url: str = os.getenv("ARC_RPC_URL", "")

    # ── CCTP — Cross-Chain Transfer Protocol ─────────────────────────────────────
    cctp_enabled:              bool = os.getenv("CCTP_ENABLED", "false").lower() == "true"
    cctp_source_rpc:           str  = os.getenv("CCTP_SOURCE_RPC",            "")
    cctp_signer_private_key:   str  = os.getenv("CCTP_SIGNER_PRIVATE_KEY",    "")
    # Contratos na chain fonte (defaults = Ethereum Sepolia)
    cctp_source_usdc:          str  = os.getenv("CCTP_SOURCE_USDC",           "0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238")
    cctp_source_token_messenger: str = os.getenv("CCTP_SOURCE_TOKEN_MESSENGER","0x9f3B8679c73C2Fef8b59B4f3444d4e156fb70AA5")
    cctp_source_domain:        int  = int(os.getenv("CCTP_SOURCE_DOMAIN",     "0"))
    # Contratos no Arc (preencher quando disponíveis via docs do hackathon)
    arc_cctp_usdc:             str  = os.getenv("ARC_CCTP_USDC",              "")
    arc_cctp_token_messenger:  str  = os.getenv("ARC_CCTP_TOKEN_MESSENGER",   "")
    arc_cctp_msg_transmitter:  str  = os.getenv("ARC_CCTP_MSG_TRANSMITTER",   "")
    arc_cctp_domain:           int  = int(os.getenv("ARC_CCTP_DOMAIN",        "26"))  # Arc testnet domain = 26

    # ── Arc Native (EVM direto — sem Circle W3S) ─────────────────────────────────
    arc_agent_private_key: str = os.getenv("ARC_AGENT_PRIVATE_KEY", "")
    arc_usdc_address:      str = os.getenv("ARC_USDC_ADDRESS",      "")
    arc_chain_id:          int = int(os.getenv("ARC_CHAIN_ID",      "0"))  # 0 = auto
    # Teto de transferências gasless (EIP-3009) por endereço, por hora. O gas de
    # cada uma sai da conta do relay (~0.002 USDC), e a rota é autorizada por
    # assinatura, não por sessão — sem teto, a conta é drenável por repetição.
    arc_relay_rate_limit_per_hour: int = int(os.getenv("ARC_RELAY_RATE_LIMIT_PER_HOUR", "20"))
    # Teto GLOBAL do relay (todas as origens somadas): o limite por endereço sozinho não para quem
    # troca de endereço. 0 = sem teto. Em memória por processo se não houver Redis.
    arc_relay_global_per_hour: int = int(os.getenv("ARC_RELAY_GLOBAL_PER_HOUR", "200"))

    # ── CCTP V2 — Solana (domain 5) ───────────────────────────────────────────────
    # Program IDs reais da Circle (devnet == mainnet, confirmado em developers.circle.com).
    # Sem SDK Python oficial — instrução construída manualmente via solders (mesmo padrão
    # hand-rolled de anchor_client.py). Chave de tesouraria SEPARADA de SOLANA_ADMIN_KEYPAIR_B58
    # (que é só admin do programa xiaolee_core, nunca custodia fundos).
    solana_cctp_enabled:              bool = os.getenv("SOLANA_CCTP_ENABLED", "false").lower() == "true"
    solana_cctp_domain:               int  = int(os.getenv("SOLANA_CCTP_DOMAIN", "5"))
    solana_cctp_token_messenger_minter: str = os.getenv(
        "SOLANA_CCTP_TOKEN_MESSENGER_MINTER", "CCTPV2vPZJS2u2BBsUoscuikbYjnpFmbFsvVuJdgUMQe"
    )
    solana_cctp_message_transmitter:  str  = os.getenv(
        "SOLANA_CCTP_MESSAGE_TRANSMITTER", "CCTPV2Sm4AdWt5296sk4P66VBZ7bEhcARwFaaS9YPbeC"
    )
    solana_usdc_mint:                 str  = os.getenv("SOLANA_USDC_MINT", "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU")  # devnet
    solana_treasury_keypair_b58:      str  = os.getenv("SOLANA_TREASURY_KEYPAIR_B58", "")

    # ── CCTP V2 — Stellar (domain 27) ─────────────────────────────────────────────
    # Contratos Soroban reais da Circle (testnet, confirmado em
    # developers.circle.com/cctp/references/stellar-contracts). USDC em Stellar tem 7 casas
    # decimais (vs 6 nas demais chains) — CCTP escala automaticamente, mas o 7º decimal fica
    # retido na origem em burns. Inbound SEMPRE precisa apontar mintRecipient/destinationCaller
    # pro contrato CctpForwarder — nunca para a conta do usuário (fundos ficam presos sem
    # recovery se errar isso).
    stellar_cctp_enabled:            bool = os.getenv("STELLAR_CCTP_ENABLED", "false").lower() == "true"
    stellar_cctp_domain:             int  = int(os.getenv("STELLAR_CCTP_DOMAIN", "27"))
    stellar_cctp_token_messenger_minter: str = os.getenv(
        "STELLAR_CCTP_TOKEN_MESSENGER_MINTER", "CDNG7HXAPBWICI2E3AUBP3YZWZELJLYSB6F5CC7WLDTLTHVM74SLRTHP"
    )
    stellar_cctp_message_transmitter: str  = os.getenv(
        "STELLAR_CCTP_MESSAGE_TRANSMITTER", "CBJ6MTCKKZG73PMDZCJMSFRD7DQEMI4FKDH7CGDSV4W6FHCRBCQAVVJY"
    )
    stellar_cctp_forwarder:          str  = os.getenv(
        "STELLAR_CCTP_FORWARDER", "CA66Q2WFBND6V4UEB7RD4SAXSVIWMD6RA4X3U32ELVFGXV5PJK4T4VSZ"
    )
    # Chave de tesouraria dedicada — NUNCA reaproveitar stellar_server_secret (SEP-10, comentário
    # explícito "nunca usado para fundos" — não violar).
    stellar_treasury_secret:         str  = os.getenv("STELLAR_TREASURY_SECRET", "")

    # ── Bridge multi-chain (flags gerais) ─────────────────────────────────────────
    bridge_sandbox: bool = os.getenv("BRIDGE_SANDBOX", "true").lower() == "true"

    # ── PQC — ML-DSA-87 (FIPS 204) Receipt Signing ───────────────────────────────
    pqc_enabled:    bool = os.getenv("PQC_ENABLED",    "true").lower() == "true"
    pqc_secret_key: str  = os.getenv("PQC_SECRET_KEY", "")   # base64 sk — NUNCA commitar
    pqc_public_key: str  = os.getenv("PQC_PUBLIC_KEY", "")   # base64 pk — público, pode commitar

    # ── Agent Engine ─────────────────────────────────────────────────────────────
    claude_model:    str = os.getenv("CLAUDE_MODEL",    "claude-sonnet-4-6")
    agent_max_steps: int = int(os.getenv("AGENT_MAX_STEPS", "50"))

    # ── Stellar ──────────────────────────────────────────────────────────────────
    stellar_network: str = os.getenv("STELLAR_NETWORK", "testnet")
    stellar_horizon_url: str = os.getenv("STELLAR_HORIZON_URL", "")
    # Keypair do servidor para challenges SEP-10 (nunca usado para fundos)
    stellar_server_secret: str = os.getenv("STELLAR_SERVER_SECRET", "")
    stellar_home_domain: str = os.getenv("STELLAR_HOME_DOMAIN", "xiaolee.io")
    # Carteira que recebe micropagamentos x402
    stellar_x402_wallet: str = os.getenv("STELLAR_X402_WALLET", "")
    stellar_x402_price_xlm: float = float(os.getenv("STELLAR_X402_PRICE_XLM", "0.5"))
    stellar_x402_enabled: bool = os.getenv("STELLAR_X402_ENABLED", "true").lower() == "true"
    # Escrow nativo por milestone (Instawards D1, server/stellar_escrow_routes.py). Só Testnet.
    stellar_escrow_enabled: bool = os.getenv("STELLAR_ESCROW_ENABLED", "false").lower() == "true"
    # Patrocinador: paga reservas e fee-bump; nunca é signatário do escrow. Chave dedicada.
    stellar_escrow_sponsor_secret: str = os.getenv("STELLAR_ESCROW_SPONSOR_SECRET", "")
    # USDC de Testnet da Circle (mesmo issuer de stellar_adapter.USDC_TESTNET_ISSUER).
    stellar_escrow_usdc_issuer: str = os.getenv(
        "STELLAR_ESCROW_USDC_ISSUER", "GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5"
    )
    # Escrows criados e ainda não depositados por marca: cada um prende ~3 XLM de reserva da Xiaolee.
    stellar_escrow_max_unfunded: int = int(os.getenv("STELLAR_ESCROW_MAX_UNFUNDED", "3"))
    stellar_escrow_refund_check_s: int = max(10, int(os.getenv("STELLAR_ESCROW_REFUND_CHECK_S", "60")))

    # Headers CORS permitidos.
    cors_allowed_headers: list[str] = None

    # ── Traction / RFB-06 ────────────────────────────────────────────────────
    # Shared secret entre o agente Arc (f0ntz) e este backend.
    # Se vazio, o endpoint aceita sem autenticação (dev only).
    arc_payment_secret: str = os.getenv("ARC_PAYMENT_SECRET", "")

    # ── Circle Payments (traction) ────────────────────────────────────────────
    # circle_platform_wallet_id: wallet treasury da plataforma (paga creators).
    # circle_api_key já declarado no bloco "Arc / Circle Programmable Wallets" acima.
    circle_platform_wallet_id: str = os.getenv("CIRCLE_WALLET_ID", "")

    def __post_init__(self):
        object.__setattr__(
            self,
            "cors_allowed_origins",
            _parse_csv_env("CORS_ALLOWED_ORIGINS", "http://localhost:3000"),
        )
        cors_origin_regex = os.getenv("CORS_ALLOWED_ORIGIN_REGEX", "")
        if not cors_origin_regex and self.environment == "dev":
            cors_origin_regex = r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$"
        object.__setattr__(self, "cors_allowed_origin_regex", cors_origin_regex)
        # Headers CORS: em producao, restringir a lista minima necessaria.
        # Por padrao aceita os headers padrao REST + Authorization.
        cors_headers_default = "Content-Type,Authorization,Accept,X-Requested-With,X-Payment,X-Payment-Required,X-Arc-Secret"
        object.__setattr__(
            self,
            "cors_allowed_headers",
            _parse_csv_env("CORS_ALLOWED_HEADERS", cors_headers_default),
        )


settings = Settings()
