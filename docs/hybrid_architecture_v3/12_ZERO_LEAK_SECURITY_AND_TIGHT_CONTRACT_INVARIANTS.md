# 12 — Zero-Leak Security & Tight Contract Invariants Architecture

## 1. Executive Security Directive: The Zero-Loophole Invariant

In this architecture, **"tightly coupled" means mathematically and cryptographically bound**. Every boundary between components—browser, cloud coordinator, database, local edge worker, and social APIs—is governed by **Zero-Trust Contract Invariants**.

There are **zero implicit trust relationships**:
1. The Cloud **never trusts** the Edge Worker without signed cryptographic proof.
2. The Edge Worker **never trusts** the Cloud without schema validation and origin integrity.
3. The Browser **never touches or receives** raw social publishing tokens or worker credentials.
4. The Operating System **never writes** plaintext secrets to disk, logs, or environment variables.

---

## 2. The 10 Non-Negotiable Contract Invariants

```
┌────────────────────────────────────────────────────────────────────────┐
│                      THE 10 ZERO-LOOPHOLE INVARIANTS                   │
│                                                                        │
│  [1] Zero-Cloud-Credential Invariant: Social tokens NEVER leave edge.  │
│  [2] Monotonic Fencing Invariant: Stale workers physically rejected.   │
│  [3] Two-Phase Cryptographic Approval: Hash-bound human release gate.  │
│  [4] Anti-SSRF Kernel Firewall: Strictly blocks private IP ranges.     │
│  [5] Replay-Shield Invariant: Nonce + timestamp deduplication window.  │
│  [6] Constant-Time Secret Verification: Zero timing side-channel leaks.│
│  [7] Automated Redaction Invariant: Zero tokens or PII in logs/stacks. │
│  [8] Isolated Process VRAM Invariant: 100% memory reclaim on exit.     │
│  [9] Ephemeral Preview Invariant: Cryptographic 24h cloud auto-purge.   │
│  [10] Two-Phase Disk Commit Invariant: Zero corrupt/half-written media.│
└────────────────────────────────────────────────────────────────────────┘
```

---

## 3. Detailed Contract Invariants

### Invariant 1: Zero-Cloud-Credential Invariant (Fail-Closed Token Boundary)
* **The Vulnerability:** Traditional SaaS platforms store user YouTube, Instagram, and Facebook refresh tokens in cloud databases. A single SQL injection, misconfigured backup, or cloud breach leaks thousands of user social accounts.
* **Tight Contract Enforcement:**
  - Social media OAuth refresh tokens **NEVER enter the cloud control plane**.
  - Tokens are negotiated via desktop PKCE on loopback or end-to-end encrypted to the workstation's Ed25519 public key.
  - Stored strictly in the **Windows Credential Manager** (`win32cred`) on the local workstation and backed up only inside a user-passphrase-derived **AES-256-GCM encrypted vault** (`social_tokens.vault`).
  - Cloud database compromise exposes **zero user publishing credentials**.

### Invariant 2: Monotonic Fencing Invariant (Zero Split-Brain Overwrites)
* **The Vulnerability:** Worker A experiences a network freeze. Cloud reassigns job to Worker B. Worker A wakes up and blindly writes its results, overwriting Worker B or corrupting the project revision.
* **Tight Contract Enforcement:**
  - Every job lease increments an immutable 64-bit integer: `fence = fence + 1`.
  - Every edge sync, progress update, and completion payload must include `fence`.
  - Database updates enforce:
    ```sql
    UPDATE private.jobs 
    SET state = :new_state, ...
    WHERE id = :job_id AND fence = :submitted_fence;
    ```
  - If `submitted_fence != current_fence`, the database rejects the update with HTTP `409 LEASE_STALE`. Stale workers are physically barred from mutating state.

### Invariant 3: Two-Phase Cryptographic Approval (Zero Accidental or Autonomous Posts)
* **The Vulnerability:** A bug in an automated pipeline auto-posts an unverified, hallucinated, or inappropriate AI clip to a public brand channel.
* **Tight Contract Enforcement:**
  - AI and render pipelines **can never trigger a social publish intent**.
  - A publish intent requires an explicit cryptographic approval record:
    ```json
    {
      "approval_id": "app_9821a",
      "revision_id": "rev_3",
      "artifact_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
      "metadata_hash": "a1b2c3d4e5f6...",
      "approved_destinations": ["youtube_channel_123"],
      "approved_by_user_id": "usr_c891",
      "approval_timestamp": "2026-11-23T12:00:00Z"
    }
    ```
  - Before the local worker transfers a single byte to YouTube or Instagram:
    1. It hashes the physical local `.mp4` file (`SHA-256`).
    2. It compares `local_file_hash == approval.artifact_sha256`.
    3. If a single byte differs (or if the user edited a subtitle after approval), publishing is blocked immediately with `422 APPROVAL_HASH_MISMATCH`.

### Invariant 4: Strict SSRF Kernel Firewall (Zero Internal Network Probing)
* **The Vulnerability:** An attacker feeds a video URL like `http://169.254.169.254/latest/meta-data/` (cloud AWS/Render metadata service) or `http://127.0.0.1:8000/internal-admin` to extract cloud keys or scan the user's home LAN.
* **Tight Contract Enforcement:**
  - The embedded SSRF Validator executes before any socket connection:
    ```python
    import ipaddress
    import socket
    from urllib.parse import urlparse

    BLOCKED_CIDRS = [
        ipaddress.ip_network("0.0.0.0/8"),
        ipaddress.ip_network("10.0.0.0/8"),          # RFC 1918 Private
        ipaddress.ip_network("127.0.0.0/8"),         # Loopback
        ipaddress.ip_network("169.254.0.0/16"),      # Link-Local / AWS Metadata
        ipaddress.ip_network("172.16.0.0/12"),       # RFC 1918 Private
        ipaddress.ip_network("192.168.0.0/16"),      # RFC 1918 Home LAN
        ipaddress.ip_network("::1/128"),             # IPv6 Loopback
        ipaddress.ip_network("fc00::/7"),            # IPv6 Unique Local
        ipaddress.ip_network("fe80::/10"),           # IPv6 Link-Local
    ]

    def assert_url_safe_from_ssrf(target_url: str):
        parsed = urlparse(target_url)
        if parsed.scheme.lower() not in ("https", "http"):
            raise ValueError("Only HTTP/HTTPS protocols permitted.")
        
        # Resolve all DNS IPs for the hostname
        resolved_ips = socket.getaddrinfo(parsed.hostname, parsed.port or 443)
        for _, _, _, _, sockaddr in resolved_ips:
            ip_obj = ipaddress.ip_address(sockaddr[0])
            for blocked_net in BLOCKED_CIDRS:
                if ip_obj in blocked_net:
                    raise PermissionError(f"SSRF Block: Destination {ip_obj} is a prohibited private or link-local address.")
    ```
  - Redirects are validated per-hop against the same firewall rules.

### Invariant 5: Replay-Shield & Idempotency Invariant (Zero Duplicate Requests)
* **The Vulnerability:** A dropped network connection causes an edge worker or client to retry a request, causing double charging of daily quotas or duplicate job claims.
* **Tight Contract Enforcement:**
  - Mutating requests must include an `Idempotency-Key` and a client timestamp:
    $$\text{Payload Fingerprint} = \text{SHA256}(\text{Method} + \text{Path} + \text{Body} + \text{Principal})$$
  - Handled requests are recorded in `private.api_idempotency` with a 24-hour TTL:
    - If the exact same key arrives with the **same body hash**, the server returns the cached response instantly without re-executing.
    - If the key arrives with a **different body hash**, the server rejects it with HTTP `409 IDEMPOTENCY_CONFLICT`.

### Invariant 6: Constant-Time Secret Verification (Zero Timing Side-Channel Leaks)
* **The Vulnerability:** Standard string comparison (`if token == expected_token`) terminates early on the first mismatched byte, allowing attackers to measure nanosecond response latency differences to guess secret tokens byte-by-byte.
* **Tight Contract Enforcement:**
  - All token comparisons (Worker Token, Studio API Key, HMAC signatures) strictly use **constant-time comparisons**:
    ```python
    import hmac

    def verify_token_constant_time(provided: str, expected: str) -> bool:
        if not provided or not expected:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
    ```

### Invariant 7: Automated Log Sanitization & Redaction Engine
* **The Vulnerability:** Crash dumps, stack traces, or debug logs print full URLs or HTTP headers containing bearer tokens or sensitive transcripts.
* **Tight Contract Enforcement:**
  - All logging formatters wrap output with an **Automated Redaction Filter**:
    - Any header matching `Authorization`, `X-Worker-Token`, `X-API-Key`, or `Cookie` is masked to `[REDACTED]`.
    - Resumable upload URLs containing session tokens are stripped of query parameters and tokens.
    - Transcripts are never written to server access logs.

### Invariant 8: Subprocess VRAM Isolation Invariant (Zero Memory Leaks)
* **The Vulnerability:** CTranslate2 / Faster-Whisper fails to free CUDA memory pools within long-running Python processes, leaking 1.5 GB VRAM until FFmpeg NVENC crashes.
* **Tight Contract Enforcement:**
  - GPU stages run in **isolated operating system child processes**.
  - The process writes output to disk, signals completion via IPC/pipe, and **terminates**.
  - The Windows OS Kernel kernel-cleans 100% of GPU allocations on process handle close.

### Invariant 9: Ephemeral Preview Storage Invariant (Zero Cloud Storage Leaks)
* **The Vulnerability:** 720p review proxies accumulate over months in Supabase Storage, exhausting the 1 GB free quota.
* **Tight Contract Enforcement:**
  - Cloud review proxies are tagged with immutable TTL metadata: `expires_at = now() + interval '24 hours'`.
  - Signed playback URLs expire in **15 minutes**.
  - Automated pruner deletes expired storage objects every 6 hours.
  - Bucket is configured with `public: false` (strictly requires signed JWT/read token).

### Invariant 10: Two-Phase Disk Commit Invariant (Zero Corrupted Media Artifacts)
* **The Vulnerability:** Workstation loses power while FFmpeg is writing an output MP4, leaving a half-written file that causes downstream players to hang.
* **Tight Contract Enforcement:**
  - Writes occur strictly to `filename.part`.
  - Output is verified via `ffprobe` (probes duration, container integrity, and audio/video stream presence).
  - Only after validation passes is `os.replace("filename.part", "filename.mp4")` executed.
  - Database checkpoint is committed *after* successful atomic rename.

---

## 4. Cryptographic Proof Matrix

| Layer | Algorithm / Standard | Purpose | Key Storage Location |
|---|---|---|---|
| **Device Identity** | Ed25519 (RFC 8032) | Workstation identity proof & pairing challenge | Local Workstation Vault (`id_ed25519`) |
| **Worker Bearer Token** | 256-bit CSPRNG (`secrets.token_hex(32)`) | Fast authenticated worker sync | Windows Credential Manager |
| **Encrypted Token Vault** | AES-256-GCM + PBKDF2-HMAC-SHA256 (100k iters) | Portable social OAuth token backup | Local file (`social_tokens.vault`) / User Cloud |
| **Artifact Release Gate** | SHA-256 (FIPS 180-4) | Strict approval-to-rendered-video match | Cloud DB + Local Manifest |
| **API Token Check** | HMAC-SHA256 Constant-Time (`hmac.compare_digest`) | Eliminates timing attacks on auth tokens | Memory only |
| **Signed Previews** | HMAC-SHA256 Signed URLs (15-min TTL) | Ephemeral, non-public video playback | Supabase Storage Service Key |
| **Local Inter-Process Auth** | Ephemeral UUIDv4 Session Token | Secures local studio browser loopback (`127.0.0.1:8765`)| In-memory / temporary session cookie |

---

## 5. Tenancy & Row-Level Security (RLS) Policy

In Supabase PostgreSQL, tables are protected by PostgreSQL **Row-Level Security (RLS)**:

```sql
-- Enforce that users can ONLY access their own workspace's jobs
ALTER TABLE private.jobs ENABLE ROW LEVEL SECURITY;

CREATE POLICY workspace_isolation_policy ON private.jobs
FOR ALL
USING (
    workspace_id IN (
        SELECT workspace_id FROM public.memberships 
        WHERE user_id = auth.uid()
    )
);

-- Edge Workers can only claim jobs assigned to their verified device_id
CREATE POLICY worker_claim_policy ON private.jobs
FOR UPDATE
USING (
    device_id = current_setting('request.jwt.claims', true)::json->>'device_id'
    OR device_id IS NULL
);
```

This guarantees that an IDOR (Insecure Direct Object Reference) attack across different accounts or workspaces is physically impossible at the database engine level.
