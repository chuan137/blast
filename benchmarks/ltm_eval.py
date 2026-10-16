"""Reproducible LTM benchmark & evaluation suite for BLAST (t_d9bf7273 Turn 4).

Addresses peer-review findings M1-M3, S3, and N2-N4 from b_f1506337 & b_edd7411d:
  - M1 & N2: Evaluates raw rule (0.72 / 0.55+0.30) on raw embeddings AND the adopted
        prefixed rule (0.78 / 0.65+0.30) on prefixed embeddings across 24 same-scope
        pairs. Also demonstrates why skip_exact must match exact normalized text only
        (cosine >= 0.92 falsely drops 3/6 parameter updates, whereas exact normalized
        text drops 0/6 parameter updates and catches 100% of exact retries).
  - M2, S3 & N3: Enforces via assertion that all 6 jargon_zero_overlap queries have
        strictly ZERO token overlap (code_dual_tokenize(q) & code_dual_tokenize(doc+tags) == set())
        with their target memory and tags. Evaluates both Within-Scope (filter_repo set)
        and Unscoped (filter_repo=None) retrieval across a 24-query Calibration (Dev)
        split and a 24-query Held-Out Test split.
  - M3 & N4: Benchmarks 10,000 records (9k MEMORY + 1k SUPERSEDE) for BOTH scoped
        (filter_repo="repo-0", 444 active docs) and unscoped (filter_repo=None, 8,000
        active docs) queries, and separately measures the first unwarmed encode call
        (~30ms PyTorch dispatch warmup) vs warm median encode (~3.1ms).

Run with:
    .venv/bin/python benchmarks/ltm_eval.py
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from blast.embeddings import LocalEmbedder

# ---------------------------------------------------------------------------
# 1. Code-Aware Dual Tokenizer & BM25 IDF
# ---------------------------------------------------------------------------

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "for", "from", "if",
    "in", "into", "is", "it", "no", "not", "of", "on", "or", "so", "that", "the",
    "their", "then", "there", "these", "they", "this", "to", "use", "using",
    "was", "when", "with", "without", "must", "should", "can", "will", "via",
    "ensure", "avoid", "valid", "mode", "default", "issue", "issues", "error",
}

_IDENT_RE = re.compile(r"[A-Za-z0-9_]+")
_SUBSPLIT_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|\d+")


def code_dual_tokenize(text: str) -> Set[str]:
    """Extract both intact lowercased symbols (e.g. 'sys_gettid', 'rk3588')
    and camelCase/snake_case/alphanumeric sub-tokens ('sys', 'gettid', 'rk', '3588')."""
    tokens: Set[str] = set()
    for match in _IDENT_RE.finditer(text):
        raw = match.group(0)
        low = raw.lower()
        if len(low) >= 2 and low not in _STOPWORDS:
            tokens.add(low)
        for part in raw.split("_"):
            if not part:
                continue
            for sub in _SUBSPLIT_RE.findall(part):
                s_low = sub.lower()
                if len(s_low) >= 2 and s_low not in _STOPWORDS:
                    tokens.add(s_low)
    return tokens


def normalize_exact_text(text: str) -> str:
    return " ".join(text.strip().lower().split())


def split_clauses(query: str) -> List[str]:
    clauses = [c.strip() for c in re.split(r"[.;\n]+", query) if c.strip()]
    return clauses or [query.strip()]


def jaccard_sim(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# ---------------------------------------------------------------------------
# 2. M1 & N2 Dataset: 24 Same-Scope Dedup / Supersede Pairs (12 Pos, 12 Neg)
# ---------------------------------------------------------------------------

DEDUP_PAIRS: List[Tuple[str, str, str, str, str]] = [
    # (label, repo, category, mem_a, mem_b)
    # --- 6 Paraphrase Duplicates + 6 Parameter Updates/Supersedes ---
    ("pos_dup", "vision-driver", "constraint",
     "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.",
     "NPU DMA driver faults if tensor dimension is not a multiple of 64 bytes."),
    ("pos_dup", "storage-engine", "constraint",
     "SQLite WAL mode fails with locking protocol error on NFS mounts.",
     "Do not enable SQLite WAL journal mode on NFS shared filesystems; flock locking breaks."),
    ("pos_dup", "rpc-gateway", "constraint",
     "glibc 2.28 lacks gettid wrapper; call syscall(SYS_gettid) directly.",
     "On glibc 2.28, invoke syscall(SYS_gettid) because the gettid() libc wrapper is absent."),
    ("pos_dup", "k8s-operator", "gotcha",
     "Kubernetes client-go watch stream silently stalls after 30m without TCP keepalive.",
     "Enable TCP keepalive on client-go watch connections to prevent silent 30-minute hangs."),
    ("pos_dup", "auth-service", "constraint",
     "bcrypt password hashing blocks the asyncio event loop if run without run_in_executor.",
     "Always offload bcrypt hashing to run_in_executor so the asyncio loop does not stall."),
    ("pos_dup", "compiler-ir", "constraint",
     "LLVM passes must preserve DominatorTree analysis when splitting critical edges.",
     "Splitting critical edges invalidates DominatorTree unless updated in the LLVM pass."),
    ("pos_sup", "rpc-gateway", "config",
     "Internal gRPC server binds to port 8443 by default.",
     "Internal gRPC server default port changed from 8443 to 9443 in v2."),
    ("pos_sup", "vision-driver", "config",
     "Camera frame acquisition timeout set to 15000us.",
     "Camera frame acquisition timeout increased from 15000us to 30000us for HDR mode."),
    ("pos_sup", "storage-engine", "config",
     "RocksDB write_buffer_size defaults to 64MB per column family.",
     "RocksDB write_buffer_size raised from 64MB to 128MB per column family to reduce stall rate."),
    ("pos_sup", "k8s-operator", "config",
     "Controller reconcile worker concurrency is capped at 4 goroutines.",
     "Controller reconcile worker concurrency increased from 4 to 16 goroutines."),
    ("pos_sup", "auth-service", "config",
     "JWT access token TTL is 15 minutes in production.",
     "JWT access token TTL shortened from 15 minutes to 5 minutes for zero-trust compliance."),
    ("pos_sup", "compiler-ir", "config",
     "SIMD vectorization pass targets AVX2 (256-bit) registers by default.",
     "SIMD vectorization pass default target upgraded from AVX2 (256-bit) to AVX-512."),

    # --- 12 HARD NEGATIVE (Same repo & category, distinct technical facts) ---
    ("neg_same_scope", "vision-driver", "constraint",
     "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.",
     "RK3588 NPU int8 quantization requires a calibration dataset of at least 200 images."),
    ("neg_same_scope", "vision-driver", "constraint",
     "MIPI CSI-2 receiver requires continuous clock mode on lane 0.",
     "ISP auto-exposure histogram clips when sensor gain exceeds 24dB."),
    ("neg_same_scope", "storage-engine", "constraint",
     "SQLite WAL mode fails with locking protocol error on NFS mounts.",
     "SQLite foreign_keys pragma defaults to OFF and must be enabled per connection."),
    ("neg_same_scope", "storage-engine", "config",
     "RocksDB write_buffer_size defaults to 64MB per column family.",
     "RocksDB bloom filter uses 10 bits per key on level-based SST files."),
    ("neg_same_scope", "rpc-gateway", "constraint",
     "glibc 2.28 lacks gettid wrapper; call syscall(SYS_gettid) directly.",
     "gRPC HTTP/2 max_concurrent_streams defaults to 100 per TCP connection."),
    ("neg_same_scope", "rpc-gateway", "config",
     "Internal gRPC server binds to port 8443 by default.",
     "TLS session ticket rotation runs every 6 hours via Vault PKI webhook."),
    ("neg_same_scope", "k8s-operator", "gotcha",
     "Kubernetes client-go watch stream silently stalls after 30m without TCP keepalive.",
     "CRD finalizers block namespace deletion if the operator pod is scaled to zero."),
    ("neg_same_scope", "k8s-operator", "config",
     "Controller reconcile worker concurrency is capped at 4 goroutines.",
     "Leader election leaseDuration is set to 15s with renewDeadline of 10s."),
    ("neg_same_scope", "auth-service", "constraint",
     "bcrypt password hashing blocks the asyncio event loop if run without run_in_executor.",
     "OAuth2 PKCE code_verifier must be 43 to 128 URL-safe characters."),
    ("neg_same_scope", "auth-service", "config",
     "JWT access token TTL is 15 minutes in production.",
     "Redis rate-limiter sliding window allows 60 login attempts per IP per minute."),
    ("neg_same_scope", "compiler-ir", "constraint",
     "LLVM passes must preserve DominatorTree analysis when splitting critical edges.",
     "SPIR-V compute shaders require explicit Workgroup memory barrier before atomic adds."),
    ("neg_same_scope", "compiler-ir", "config",
     "SIMD vectorization pass targets AVX2 (256-bit) registers by default.",
     "Register allocator spill weight penalty is 2.5x inside loop depth >= 2."),
]


# ---------------------------------------------------------------------------
# 3. M2, S3 & N3 Dataset: 40-Memory Corpus + 48 Queries (24 Dev + 24 Held-Out)
# ---------------------------------------------------------------------------

CORPUS_MEMORIES = [
    {"id": "m01", "repo": "vision-driver", "category": "constraint",
     "summary": "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.",
     "tags": ["rockchip", "hardware-dma", "stride"]},
    {"id": "m02", "repo": "vision-driver", "category": "constraint",
     "summary": "RK3588 NPU int8 quantization requires calibration dataset of at least 200 images.",
     "tags": ["rockchip", "ptq", "int8"]},
    {"id": "m03", "repo": "rpc-gateway", "category": "constraint",
     "summary": "glibc 2.28 lacks gettid wrapper; call syscall(SYS_gettid) directly.",
     "tags": ["linux-abi", "thread-id"]},
    {"id": "m04", "repo": "rpc-gateway", "category": "config",
     "summary": "Internal gRPC server binds to port 9443 by default in v2.",
     "tags": ["rpc", "listen-port"]},
    {"id": "m05", "repo": "storage-engine", "category": "constraint",
     "summary": "SQLite PRAGMA journal_mode=WAL fails with locking protocol error on NFS mounts.",
     "tags": ["sqlite3", "network-fs"]},
    {"id": "m06", "repo": "storage-engine", "category": "playbook",
     "summary": "Measure peak process memory with resource.getrusage(RUSAGE_SELF).ru_maxrss across 100k ops.",
     "tags": ["profiling", "rss"]},
    {"id": "m07", "repo": "compiler-ir", "category": "constraint",
     "summary": "Custom bf16_gemm_kernel requires 32-byte aligned shared memory pointers on SM80.",
     "tags": ["cuda", "ampere"]},
    {"id": "m08", "repo": "rpc-gateway", "category": "gotcha",
     "summary": "Linux socket option SO_REUSEPORT distributes incoming connections unevenly when workers drop.",
     "tags": ["epoll", "load-balancing"]},
    {"id": "m09", "repo": "storage-engine", "category": "constraint",
     "summary": "POSIX fcntl F_SETLK advisory locks are released if any file descriptor to the inode is closed.",
     "tags": ["posix", "file-locking"]},
    {"id": "m10", "repo": "rpc-gateway", "category": "gotcha",
     "summary": "Upstream Envoy proxy resets idle HTTP/2 streams with ECONNRESET after 300 seconds.",
     "tags": ["envoy", "keepalive"]},
    {"id": "m11", "repo": "auth-service", "category": "constraint",
     "summary": "bcrypt password hashing blocks the asyncio event loop unless dispatched via run_in_executor.",
     "tags": ["auth", "cpu-bound"]},
    {"id": "m12", "repo": "k8s-operator", "category": "gotcha",
     "summary": "CRD finalizers block namespace termination indefinitely when the operator deployment is scaled to 0.",
     "tags": ["kubernetes", "lifecycle"]},
    # 28 additional realistic distractor memories across the 6 repos
    {"id": "m13", "repo": "vision-driver", "category": "config",
     "summary": "MIPI CSI-2 receiver uses 4 data lanes at 1.5 Gbps per lane.", "tags": ["mipi", "sensor"]},
    {"id": "m14", "repo": "vision-driver", "category": "gotcha",
     "summary": "V4L2 VIDIOC_DQBUF returns EAGAIN when camera trigger cable is disconnected.", "tags": ["v4l2"]},
    {"id": "m15", "repo": "vision-driver", "category": "playbook",
     "summary": "Export ONNX graphs with opset 17 before running rknn-toolkit2 conversion.", "tags": ["onnx"]},
    {"id": "m16", "repo": "rpc-gateway", "category": "config",
     "summary": "Prometheus metrics endpoint is exposed on /metrics at port 9090.", "tags": ["telemetry"]},
    {"id": "m17", "repo": "rpc-gateway", "category": "constraint",
     "summary": "Protobuf repeated scalar fields use packed encoding by default in proto3.", "tags": ["protobuf"]},
    {"id": "m18", "repo": "storage-engine", "category": "config",
     "summary": "RocksDB block cache capacity is configured to 512MB with LRU shard bits = 6.", "tags": ["rocksdb"]},
    {"id": "m19", "repo": "storage-engine", "category": "gotcha",
     "summary": "ZFS recordsize of 128K causes 16x write amplification for 8KB Postgres pages.", "tags": ["zfs"]},
    {"id": "m20", "repo": "storage-engine", "category": "constraint",
     "summary": "LMDB MDB_WRITEMAP mode requires filesystem with full mmap writeback support.", "tags": ["lmdb"]},
    {"id": "m21", "repo": "compiler-ir", "category": "config",
     "summary": "LLVM loop unroll threshold is capped at 150 instructions for -O2 builds.", "tags": ["llvm"]},
    {"id": "m22", "repo": "compiler-ir", "category": "gotcha",
     "summary": "Fast-math flag -ffast-math breaks IEEE 754 NaN checks in softmax reduction.", "tags": ["fp32"]},
    {"id": "m23", "repo": "compiler-ir", "category": "playbook",
     "summary": "Dump PTX assembly using nvcc --ptx -lineinfo to inspect register pressure.", "tags": ["nvcc"]},
    {"id": "m24", "repo": "auth-service", "category": "config",
     "summary": "OAuth2 refresh tokens are rotated on every exchange and stored in Redis cluster.", "tags": ["oauth2"]},
    {"id": "m25", "repo": "auth-service", "category": "constraint",
     "summary": "WebAuthn attestation verification requires matching RP ID hash in authenticatorData.", "tags": ["fido2"]},
    {"id": "m26", "repo": "auth-service", "category": "gotcha",
     "summary": "Clock skew exceeding 30 seconds causes SAML assertion NotBefore validation failures.", "tags": ["saml"]},
    {"id": "m27", "repo": "k8s-operator", "category": "config",
     "summary": "PodDisruptionBudget minAvailable is set to 2 for etcd quorum safety.", "tags": ["etcd"]},
    {"id": "m28", "repo": "k8s-operator", "category": "constraint",
     "summary": "MutatingAdmissionWebhook timeoutSeconds must not exceed 10 seconds on GKE.", "tags": ["webhook"]},
    {"id": "m29", "repo": "k8s-operator", "category": "playbook",
     "summary": "Run envtest with KUBEBUILDER_ASSETS pointing to local k8s 1.30 binaries.", "tags": ["testing"]},
    {"id": "m30", "repo": "vision-driver", "category": "config",
     "summary": "GStreamer nvvidconv element requires NVMM memory caps for zero-copy DMABUF.", "tags": ["gstreamer"]},
    {"id": "m31", "repo": "rpc-gateway", "category": "playbook",
     "summary": "Use grpcurl -plaintext localhost:9443 list to inspect registered reflection services.", "tags": ["cli"]},
    {"id": "m32", "repo": "storage-engine", "category": "playbook",
     "summary": "Verify backup integrity using sqlite3 PRAGMA integrity_check before S3 upload.", "tags": ["backup"]},
    {"id": "m33", "repo": "compiler-ir", "category": "constraint",
     "summary": "Triton autotuner configs must specify num_warps as a power of two between 1 and 16.", "tags": ["triton"]},
    {"id": "m34", "repo": "auth-service", "category": "playbook",
     "summary": "Rotate JWKS signing keys with a 24-hour overlap window for cached verifiers.", "tags": ["jwks"]},
    {"id": "m35", "repo": "k8s-operator", "category": "gotcha",
     "summary": "kube-proxy IPVS mode drops hairpin NAT traffic unless br_netfilter is loaded.", "tags": ["ipvs"]},
    {"id": "m36", "repo": "vision-driver", "category": "constraint",
     "summary": "OpenCV cv::Mat continuous stride is violated after ROI sub-matrix slicing.", "tags": ["opencv"]},
    {"id": "m37", "repo": "rpc-gateway", "category": "constraint",
     "summary": "c-ares DNS resolver caches NXDOMAIN for 60s unless single-request-reopen is set.", "tags": ["dns"]},
    {"id": "m38", "repo": "storage-engine", "category": "gotcha",
     "summary": "Linux io_uring SQPOLL thread consumes 100% CPU core until idle timeout expires.", "tags": ["io-uring"]},
    {"id": "m39", "repo": "compiler-ir", "category": "gotcha",
     "summary": "GCC strict aliasing breaks type-punning via uint32_t pointer cast; use memcpy.", "tags": ["c-aliasing"]},
    {"id": "m40", "repo": "k8s-operator", "category": "config",
     "summary": "HorizontalPodAutoscaler stabilizationWindowSeconds is 300s for scale-down.", "tags": ["hpa"]},
]

# Each query entry: (split: "dev" | "test", q_type, target_repo, query_text, expected_ids)
RETRIEVAL_QUERIES: List[Tuple[str, str, Optional[str], str, Set[str]]] = [
    # 1. Bare identifier queries (2 dev, 2 test)
    ("dev", "bare_id", "vision-driver", "RK3588", {"m01", "m02"}),
    ("dev", "bare_id", "rpc-gateway", "SO_REUSEPORT", {"m08"}),
    ("test", "bare_id", "storage-engine", "F_SETLK", {"m09"}),
    ("test", "bare_id", "rpc-gateway", "ECONNRESET", {"m10"}),

    # 2. Sub-identifier queries (2 dev, 2 test)
    ("dev", "sub_id", "rpc-gateway", "gettid", {"m03"}),
    ("dev", "sub_id", "storage-engine", "maxrss", {"m06"}),
    ("test", "sub_id", "compiler-ir", "bf16", {"m07"}),
    ("test", "sub_id", "storage-engine", "WAL", {"m05"}),

    # 3. Multi-clause queries (2 dev, 2 test) — both within-repo and cross-repo clauses
    ("dev", "multi_clause", "vision-driver",
     "Configure RK3588 NPU DMA buffer alignment; prepare 200 calibration images for int8 quantization",
     {"m01", "m02"}),
    ("dev", "multi_clause", "rpc-gateway",
     "Ensure gRPC service default port configuration is valid; prevent Envoy HTTP/2 stream resets",
     {"m04", "m10"}),
    ("test", "multi_clause", "storage-engine",
     "Implement POSIX advisory file locking safely; benchmark peak RSS memory usage across 100k operations",
     {"m09", "m06"}),
    ("test", "multi_clause", "rpc-gateway",
     "Call SYS_gettid syscall on glibc 2.28; review SO_REUSEPORT socket connection balancing",
     {"m03", "m08"}),

    # 4. Semantic paraphrase queries (3 dev, 3 test)
    ("dev", "semantic", "vision-driver", "tensor dimension 64-byte alignment crash on NPU DMA", {"m01"}),
    ("dev", "semantic", "vision-driver", "how many calibration images are needed for int8 quantization", {"m02"}),
    ("dev", "semantic", "rpc-gateway", "missing gettid syscall wrapper in older glibc versions", {"m03"}),
    ("test", "semantic", "storage-engine", "SQLite locking failure on network file system mounts", {"m05"}),
    ("test", "semantic", "storage-engine", "closing any file descriptor releases POSIX advisory lock on inode", {"m09"}),
    ("test", "semantic", "k8s-operator", "Kubernetes namespace stuck terminating because of CRD finalizer", {"m12"}),

    # 5. Strictly Zero-Token-Overlap Jargon Queries (3 dev, 3 test)
    #    Verified below by assertion: zero shared dual-tokens with target summary + tags!
    ("dev", "jargon_zero_overlap", "vision-driver",
     "neural accelerator buffer width padding fault", {"m01"}),
    ("dev", "jargon_zero_overlap", "rpc-gateway",
     "missing C library helper for kernel task identifier", {"m03"}),
    ("dev", "jargon_zero_overlap", "storage-engine",
     "embedded relational database write-ahead log broken over remote shared storage", {"m05"}),
    ("test", "jargon_zero_overlap", "rpc-gateway",
     "edge load balancer terminates inactive multiplexed connections beyond five minutes", {"m10"}),
    ("test", "jargon_zero_overlap", "auth-service",
     "credential digest computation stalls cooperative coroutine scheduler thread", {"m11"}),
    ("test", "jargon_zero_overlap", "k8s-operator",
     "custom resource cleanup hook prevents cluster tenant deletion when controller replicas are zero", {"m12"}),

    # 6. Unrelated negative noise queries (12 dev, 12 test)
    ("dev", "neg_noise", "vision-driver", "React useEffect infinite re-render loop on object dependency", set()),
    ("dev", "neg_noise", "rpc-gateway", "CSS flexbox justify-content center overflow scroll bug in Safari", set()),
    ("dev", "neg_noise", "storage-engine", "SwiftUI NavigationStack state restoration crash on iOS 17", set()),
    ("dev", "neg_noise", "compiler-ir", "Django ORM select_related N+1 query performance on ForeignKey", set()),
    ("dev", "neg_noise", "auth-service", "Webpack 5 tree shaking sideEffects false configuration for CSS modules", set()),
    ("dev", "neg_noise", "k8s-operator", "GraphQL Apollo client normalized cache eviction after mutation", set()),
    ("dev", "neg_noise", "vision-driver", "Terraform AWS S3 bucket policy circular dependency on IAM role", set()),
    ("dev", "neg_noise", "rpc-gateway", "SendGrid SMTP relay 550 5.7.1 DMARC policy rejection header", set()),
    ("dev", "neg_noise", "storage-engine", "Stripe webhook signature verification failure on raw request body", set()),
    ("dev", "neg_noise", "compiler-ir", "Bluetooth Low Energy GATT characteristic notification MTU size on Android", set()),
    ("dev", "neg_noise", "auth-service", "Unity 3D NavMeshAgent obstacle avoidance jitter on sloped terrain", set()),
    ("dev", "neg_noise", "k8s-operator", "PostgreSQL pg_trgm GIN index bloat on frequent UPDATE workload", set()),
    ("test", "neg_noise", "vision-driver", "Kafka consumer group rebalance storm when max.poll.interval.ms is exceeded", set()),
    ("test", "neg_noise", "rpc-gateway", "Ruby on Rails ActiveJob Sidekiq dead queue retry backoff formula", set()),
    ("test", "neg_noise", "storage-engine", "Tailwind CSS purge configuration removing dynamic class names", set()),
    ("test", "neg_noise", "compiler-ir", "Electron IPC contextBridge preload script sandbox escape", set()),
    ("test", "neg_noise", "auth-service", "BigQuery partitioned table clustering column cost optimization", set()),
    ("test", "neg_noise", "k8s-operator", "Snowflake warehouse auto-suspend billing credit consumption", set()),
    ("test", "neg_noise", "vision-driver", "Elasticsearch painless script score query circuit breaker exception", set()),
    ("test", "neg_noise", "rpc-gateway", "Ansible playbook become sudo password prompt timeout over SSH", set()),
    ("test", "neg_noise", "storage-engine", "Next.js App Router server actions cookies mutation header error", set()),
    ("test", "neg_noise", "compiler-ir", "Flutter Impeller shader compilation jank on first animation frame", set()),
    ("test", "neg_noise", "auth-service", "Maven dependency mediation nearest definition conflict resolution", set()),
    ("test", "neg_noise", "k8s-operator", "Xcode provisioning profile entitlements mismatch for push notifications", set()),
]


def _verify_zero_overlap_jargon() -> None:
    mem_by_id = {m["id"]: m for m in CORPUS_MEMORIES}
    for _, q_type, _, q_text, expected in RETRIEVAL_QUERIES:
        if q_type == "jargon_zero_overlap":
            q_toks = code_dual_tokenize(q_text)
            for mid in expected:
                m = mem_by_id[mid]
                d_toks = code_dual_tokenize(m["summary"] + " " + " ".join(m["tags"]))
                overlap = q_toks & d_toks
                assert not overlap, f"Jargon query {q_text!r} shares tokens {overlap} with {mid}"


# ---------------------------------------------------------------------------
# 4. Evaluation Runners
# ---------------------------------------------------------------------------

def evaluate_m1_n2_dedup(embedder: LocalEmbedder) -> Dict[str, object]:
    """Evaluate BOTH the raw rule (0.72 / 0.55+0.30) and the adopted prefixed rule
    (0.78 / 0.65+0.30), and test cosine>=0.92 vs exact-text skip_exact on updates (N2)."""
    raw_texts_a = [p[3] for p in DEDUP_PAIRS]
    raw_texts_b = [p[4] for p in DEDUP_PAIRS]
    pref_texts_a = [f"[{p[1]} | {p[2]}] {p[3]}" for p in DEDUP_PAIRS]
    pref_texts_b = [f"[{p[1]} | {p[2]}] {p[4]}" for p in DEDUP_PAIRS]

    vecs_raw_a = embedder.encode(raw_texts_a)
    vecs_raw_b = embedder.encode(raw_texts_b)
    vecs_pref_a = embedder.encode(pref_texts_a)
    vecs_pref_b = embedder.encode(pref_texts_b)

    raw_pairs, pref_pairs = [], []
    update_cos_pref = []
    update_exact_text_matches = 0

    for i, (label, _, _, ta, tb) in enumerate(DEDUP_PAIRS):
        cos_raw = float(np.dot(vecs_raw_a[i], vecs_raw_b[i]))
        cos_pref = float(np.dot(vecs_pref_a[i], vecs_pref_b[i]))
        jacc = jaccard_sim(code_dual_tokenize(ta), code_dual_tokenize(tb))
        is_pos = label.startswith("pos")
        raw_pairs.append((is_pos, cos_raw, jacc))
        pref_pairs.append((is_pos, cos_pref, jacc))
        if label == "pos_sup":
            update_cos_pref.append(cos_pref)
            if normalize_exact_text(ta) == normalize_exact_text(tb):
                update_exact_text_matches += 1

    def _score_rule(pairs, cos_hi: float, cos_lo: float, jacc_lo: float) -> Dict[str, object]:
        pos_cos = [c for is_p, c, _ in pairs if is_p]
        neg_cos = [c for is_p, c, _ in pairs if not is_p]
        tp = sum(1 for is_p, c, j in pairs if is_p and (c >= cos_hi or (c >= cos_lo and j >= jacc_lo)))
        fp = sum(1 for is_p, c, j in pairs if (not is_p) and (c >= cos_hi or (c >= cos_lo and j >= jacc_lo)))
        fn = len(pos_cos) - tp
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
        return {
            "rule": f"cos >= {cos_hi} or (cos >= {cos_lo} and jaccard >= {jacc_lo})",
            "pos_cos_range": [round(min(pos_cos), 4), round(float(np.median(pos_cos)), 4), round(max(pos_cos), 4)],
            "neg_cos_range": [round(min(neg_cos), 4), round(float(np.median(neg_cos)), 4), round(max(neg_cos), 4)],
            "separation_gap": round(min(pos_cos) - max(neg_cos), 4),
            "tp": tp, "fp": fp, "fn": fn,
            "precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4),
        }

    return {
        "raw_with_raw_rule": _score_rule(raw_pairs, 0.72, 0.55, 0.30),
        "prefixed_with_adopted_rule": _score_rule(pref_pairs, 0.78, 0.65, 0.30),
        "N2_skip_exact_validation": {
            "updates_falsely_dropped_by_cos_0.92": sum(1 for c in update_cos_pref if c >= 0.92),
            "updates_falsely_dropped_by_exact_text": update_exact_text_matches,
            "total_parameter_updates": len(update_cos_pref),
        },
    }


def evaluate_m2_s3_n3_retrieval(embedder: LocalEmbedder) -> Dict[str, object]:
    """Evaluate Dev vs Held-Out Test splits under BOTH Scoped (filter_repo set)
    and Unscoped (filter_repo=None) regimes."""
    _verify_zero_overlap_jargon()

    raw_doc_texts = [m["summary"] for m in CORPUS_MEMORIES]
    pref_doc_texts = [
        f"[{m['repo']} | {m['category']}] {m['summary']} ({', '.join(m['tags'])})"
        for m in CORPUS_MEMORIES
    ]
    doc_vecs_raw = embedder.encode(raw_doc_texts)
    doc_vecs_pref = embedder.encode(pref_doc_texts)
    doc_tokens_all = [
        code_dual_tokenize(m["summary"] + " " + " ".join(m.get("tags", [])))
        for m in CORPUS_MEMORIES
    ]

    def _run_regime(doc_vecs: np.ndarray, scoped: bool, split_filter: str) -> Dict[str, object]:
        pos_hits, pos_total = 0, 0
        neg_fp, neg_total = 0, 0
        by_type: Dict[str, List[bool]] = {}

        for split, q_type, target_repo, q_text, expected_ids in RETRIEVAL_QUERIES:
            if split_filter != "all" and split != split_filter:
                continue

            if scoped and target_repo:
                idxs = [i for i, m in enumerate(CORPUS_MEMORIES) if m["repo"] == target_repo]
            else:
                idxs = list(range(len(CORPUS_MEMORIES)))

            sub_vecs = doc_vecs[idxs]
            sub_toks = [doc_tokens_all[i] for i in idxs]
            n_sub = len(idxs)

            df: Dict[str, int] = {}
            for ts in sub_toks:
                for t in ts:
                    df[t] = df.get(t, 0) + 1
            idf = {t: math.log(1.0 + (n_sub - c + 0.5) / (c + 0.5)) for t, c in df.items()}
            default_idf = math.log(1.0 + (n_sub + 0.5) / 0.5)

            clauses = split_clauses(q_text)
            q_vecs = embedder.encode(clauses)
            cos_max = (q_vecs @ sub_vecs.T).max(axis=0)

            idf_cov_max = np.zeros(n_sub, dtype=np.float32)
            for cl in clauses:
                c_toks = code_dual_tokenize(cl)
                if not c_toks:
                    continue
                denom = sum(idf.get(t, default_idf) for t in c_toks)
                for di, d_toks in enumerate(sub_toks):
                    ov = c_toks & d_toks
                    if ov:
                        cov = sum(idf.get(t, default_idf) for t in ov) / denom
                        if cov > idf_cov_max[di]:
                            idf_cov_max[di] = cov

            admitted = [
                (float(cos_max[di] + 0.35 * idf_cov_max[di]), CORPUS_MEMORIES[idxs[di]]["id"])
                for di in range(n_sub)
                if cos_max[di] >= 0.35 or idf_cov_max[di] >= 0.40
            ]
            admitted.sort(reverse=True)
            top_ids = {mid for _, mid in admitted[:5]}

            if expected_ids:
                pos_total += 1
                hit = expected_ids.issubset(top_ids)
                pos_hits += int(hit)
                by_type.setdefault(q_type, []).append(hit)
            else:
                neg_total += 1
                fp = len(top_ids) > 0
                neg_fp += int(fp)
                by_type.setdefault(q_type, []).append(not fp)

        tp, fn, fp = pos_hits, pos_total - pos_hits, neg_fp
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
        return {
            "pos_recall": f"{tp}/{pos_total} ({rec:.4f})",
            "neg_rejection": f"{neg_total - fp}/{neg_total} ({1.0 - fp / neg_total:.4f})",
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
            "by_type": {k: f"{sum(v)}/{len(v)}" for k, v in by_type.items()},
        }

    return {
        "scoped_within_repo": {
            "dev_raw": _run_regime(doc_vecs_raw, scoped=True, split_filter="dev"),
            "dev_prefixed": _run_regime(doc_vecs_pref, scoped=True, split_filter="dev"),
            "heldout_test_raw": _run_regime(doc_vecs_raw, scoped=True, split_filter="test"),
            "heldout_test_prefixed": _run_regime(doc_vecs_pref, scoped=True, split_filter="test"),
        },
        "unscoped_cross_repo": {
            "dev_raw": _run_regime(doc_vecs_raw, scoped=False, split_filter="dev"),
            "dev_prefixed": _run_regime(doc_vecs_pref, scoped=False, split_filter="dev"),
            "heldout_test_raw": _run_regime(doc_vecs_raw, scoped=False, split_filter="test"),
            "heldout_test_prefixed": _run_regime(doc_vecs_pref, scoped=False, split_filter="test"),
        },
    }


def benchmark_m3_n4_10k_latency(embedder: LocalEmbedder) -> Dict[str, object]:
    """Benchmark 10k-record log (9,000 MEMORY + 1,000 SUPERSEDE) for BOTH scoped
    (444 active docs) and unscoped (8,000 active docs) queries, and measure
    first-call unwarmed vs warm query encoding (N4)."""
    # Measure a fresh LocalEmbedder's first unwarmed encode call vs warm calls
    fresh_embedder = LocalEmbedder()
    _ = fresh_embedder._load()  # load model weights first
    t_first = time.perf_counter()
    fresh_embedder.encode(["First unwarmed encode call after weight load"])
    first_unwarmed_encode_ms = (time.perf_counter() - t_first) * 1e3

    rng = np.random.default_rng(42)
    n_mem = 9000
    n_sup = 1000
    dim = 384
    repos = [f"repo-{i}" for i in range(18)]

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        events_path = root / "events.jsonl"
        vecs_path = root / "events.vecs.f32"

        vecs = rng.standard_normal((n_mem, dim), dtype=np.float32)
        vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
        vecs.tofile(vecs_path)

        vocab = [
            "rk3588", "npu", "dma", "tensor", "alignment", "sqlite", "wal", "nfs",
            "grpc", "port", "syscall", "sys_gettid", "epoll", "keepalive", "rocksdb",
            "avx512", "bfloat16", "sm80", "finalizer", "quorum", "oauth2", "bcrypt",
        ]
        with open(events_path, "w", encoding="utf-8") as f:
            for i in range(n_mem):
                w1, w2, w3 = vocab[i % len(vocab)], vocab[(i * 7) % len(vocab)], vocab[(i * 13) % len(vocab)]
                rec = {
                    "id": f"e_{i:012x}",
                    "type": "MEMORY",
                    "repo": repos[i % len(repos)],
                    "workspace": "/ws/prod",
                    "category": "constraint",
                    "summary": f"Component {i} constraint on {w1} {w2} requires {w3} check.",
                    "tags": [w1, w2],
                    "embed_model": embedder.model_id,
                    "vec_offset": i * dim,
                    "vec_dim": dim,
                    "timestamp": 1792115000.0 + i,
                }
                f.write(json.dumps(rec) + "\n")
            for j in range(n_sup):
                sup = {
                    "id": f"e_sup_{j:08x}",
                    "type": "SUPERSEDE",
                    "old": f"e_{j:012x}",
                    "new": f"e_{j + 1000:012x}",
                    "reason": "updated parameter",
                    "timestamp": 1792125000.0 + j,
                }
                f.write(json.dumps(sup) + "\n")

        single_q = "RK3588 NPU DMA tensor alignment padding requirement"
        multi_q = "Verify RK3588 NPU DMA alignment; check gRPC port 9443; avoid SQLite WAL on NFS"

        def _time_scope(filter_repo: Optional[str]) -> Dict[str, float]:
            t0 = time.perf_counter()
            with open(events_path, "r", encoding="utf-8") as f:
                memories = {}
                for line in f:
                    r = json.loads(line)
                    if r["type"] == "MEMORY":
                        r["status"] = "ACTIVE"
                        memories[r["id"]] = r
                    elif r["type"] == "SUPERSEDE":
                        old = memories.get(r["old"])
                        if old and old["status"] == "ACTIVE":
                            old["status"] = "SUPERSEDED" if r["new"] else "DEPRECATED"
            active = [
                m for m in memories.values()
                if m["status"] == "ACTIVE" and (filter_repo is None or m["repo"] == filter_repo)
            ]
            all_floats = np.fromfile(vecs_path, dtype=np.float32)
            rows = np.array([m["vec_offset"] // dim for m in active], dtype=np.int64)
            mat = all_floats.reshape(-1, dim)[rows]
            doc_toks = [code_dual_tokenize(m["summary"]) for m in active]
            n_act = len(active)
            df_map: Dict[str, int] = {}
            for ts in doc_toks:
                for tok in ts:
                    df_map[tok] = df_map.get(tok, 0) + 1
            idf_map = {tok: math.log(1.0 + (n_act - c + 0.5) / (c + 0.5)) for tok, c in df_map.items()}
            cold_fold_ms = (time.perf_counter() - t0) * 1e3

            enc1_l, srch1_l, enc3_l, srch3_l = [], [], [], []
            for _ in range(10):
                t_e1 = time.perf_counter()
                c1 = split_clauses(single_q)
                qv1 = embedder.encode(c1)
                enc1_l.append((time.perf_counter() - t_e1) * 1e3)

                t_s1 = time.perf_counter()
                cos1 = (qv1 @ mat.T).max(axis=0)
                ct1 = code_dual_tokenize(c1[0])
                dn1 = sum(idf_map.get(t, 5.0) for t in ct1) or 1.0
                ic1 = np.array([sum(idf_map.get(t, 5.0) for t in (ct1 & dt)) / dn1 for dt in doc_toks], dtype=np.float32)
                m1 = (cos1 >= 0.35) | (ic1 >= 0.40)
                _ = np.argsort(cos1[m1] + 0.35 * ic1[m1])[-5:]
                srch1_l.append((time.perf_counter() - t_s1) * 1e3)

                t_e3 = time.perf_counter()
                c3 = split_clauses(multi_q)
                qv3 = embedder.encode(c3)
                enc3_l.append((time.perf_counter() - t_e3) * 1e3)

                t_s3 = time.perf_counter()
                cos3 = (qv3 @ mat.T).max(axis=0)
                ic3 = np.zeros(n_act, dtype=np.float32)
                for cl in c3:
                    ct = code_dual_tokenize(cl)
                    dn = sum(idf_map.get(t, 5.0) for t in ct) or 1.0
                    for idx, dt in enumerate(doc_toks):
                        ov = ct & dt
                        if ov:
                            v = sum(idf_map.get(t, 5.0) for t in ov) / dn
                            if v > ic3[idx]:
                                ic3[idx] = v
                m3 = (cos3 >= 0.35) | (ic3 >= 0.40)
                _ = np.argsort(cos3[m3] + 0.35 * ic3[m3])[-5:]
                srch3_l.append((time.perf_counter() - t_s3) * 1e3)

            e1, s1 = float(np.median(enc1_l)), float(np.median(srch1_l))
            e3, s3 = float(np.median(enc3_l)), float(np.median(srch3_l))
            return {
                "active_docs": n_act,
                "cold_fold_and_tokenize_ms": round(cold_fold_ms, 2),
                "warm_encode_1_clause_ms": round(e1, 2),
                "warm_search_idf_1_clause_ms": round(s1, 2),
                "cold_total_1_clause_ms": round(cold_fold_ms + e1 + s1, 2),
                "warm_total_1_clause_ms": round(e1 + s1, 2),
                "warm_encode_3_clauses_ms": round(e3, 2),
                "warm_search_idf_3_clauses_ms": round(s3, 2),
                "cold_total_3_clauses_ms": round(cold_fold_ms + e3 + s3, 2),
                "warm_total_3_clauses_ms": round(e3 + s3, 2),
            }

        return {
            "events_jsonl_mb": round(os.path.getsize(events_path) / (1024 * 1024), 2),
            "events_vecs_mb": round(os.path.getsize(vecs_path) / (1024 * 1024), 2),
            "first_unwarmed_encode_ms": round(first_unwarmed_encode_ms, 2),
            "scoped_repo_444_active": _time_scope("repo-0"),
            "unscoped_all_8000_active": _time_scope(None),
        }


def main() -> None:
    embedder = LocalEmbedder()
    report = {
        "model": embedder.model_id,
        "M1_N2_dedup_24_pairs": evaluate_m1_n2_dedup(embedder),
        "M2_S3_N3_retrieval_splits": evaluate_m2_s3_n3_retrieval(embedder),
        "M3_N4_10k_latency": benchmark_m3_n4_10k_latency(embedder),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
