#!/usr/bin/env bash
# 推广看板 · 第一阶段
# 在 Mac 上、blast 仓库根目录运行（需要 blast-server 在跑）：
#   bash docs/promo/board.sh
# 只建第一阶段：每个任务先放输入已知的那几步，后续步骤看结果再加（见文件末尾）。
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
export BLAST_AUTHOR=human
blast project show

L=docs/promo/landscape.md
tid() { sed -nE 's/.*task (t[0-9]+):.*/\1/p' | head -1; }

# ── 任务 A：定位与 README 首页（会改 README，所以用 worktree）──────────────
A=$(blast bb declare "推广：定位与 README 首页" --tag promo --worktree --max-cost 4 \
  --goal "让第一次来的人 10 秒内看懂 Blast 解决什么问题、和 Beads / claude-mem / taskops 等有什么不同。产出：一句话定位、对比表、精简后的 README 首页。" \
  --constraint "README 首页只放：定位、演示、快速开始、对比表；CLI 和 HTTP API 细节移到 docs/" \
  --constraint "对比要公平：只写对方 README 里能查到的事实，附链接" \
  --ref "$L" | tid)
[ -n "$A" ] || { echo "没拿到任务 id，停下"; exit 1; }; echo "A = $A"

blast bb add "$A" "对比同类项目，给出 3 个定位候选" --role explorer --key compare \
  --goal "读 docs/promo/landscape.md 和本仓库的 README.md、ARCHITECTURE.md。需要时用 curl 抓 raw.githubusercontent.com 上各项目的 README 核对。产出：(1) Blast vs 同类项目的对比表，每行一个项目；(2) 3 个一句话定位候选，每个配一句理由和它最适合吸引的人群。" \
  --ref "$L"

blast bb add "$A" "选定定位和主打差异点" --role human --key position --after compare \
  --goal "从 @compare 的 3 个候选里选一个（或改写），并确定 README 首页主打哪 2–3 个差异点。"

blast set "$A" --director none --run running

# ── 任务 B：降低试用门槛（后续会改代码，用 worktree）────────────────────────
B=$(blast bb declare "推广：降低试用门槛" --tag promo --worktree --max-cost 3 \
  --goal "让一个陌生的 Linux 或 macOS 用户 5 分钟内装好并看到 agent 在看板上干活。先审计，再按审计结果逐项修。" \
  --constraint "审计阶段只读，不改代码" | tid)
[ -n "$B" ] || { echo "没拿到任务 id，停下"; exit 1; }; echo "B = $B"

blast bb add "$B" "审计首次安装和试用的阻碍" --role explorer --key audit \
  --goal "从一个新用户的角度走一遍 README 的 Quick start，列出所有阻碍，按严重程度排序。至少检查：写死的 /Users/... 路径和 launchd-only 的服务安装；默认端口 8765 与 MCP Agent Mail 冲突；无鉴权时 --host 0.0.0.0 的风险；是否能 pip/uvx 安装；能否做成 Claude Code plugin；examples/ 里有没有 5 分钟能跑通的例子。每条给出建议的修法和工作量估计。"

blast set "$B" --director none --run running

# ── 任务 C：发布渠道调研（只读，不需要 worktree）────────────────────────────
C=$(blast bb declare "推广：发布渠道与素材" --tag promo --max-cost 2 \
  --goal "确定在哪些渠道发、各自的规则和格式，之后再起草每个渠道的帖子。" \
  --ref "$L" | tid)
[ -n "$C" ] || { echo "没拿到任务 id，停下"; exit 1; }; echo "C = $C"

blast bb add "$C" "整理发布渠道清单和各自规则" --role explorer --key channels \
  --goal "整理一张表：Show HN、r/ClaudeAI、r/ClaudeCode、r/LocalLLaMA、awesome-claude-code 等 awesome 列表、Anthropic/Claude Code Discord、V2EX 分享创造、掘金、知乎、即刻。每行写：受众、自我推广规则、标题/格式要求、最佳发布时间、需要准备的素材（GIF、长文、benchmark）。能 curl 到的规则页就核对一下，查不到的标 *Hypothesis:*。"

blast set "$C" --director none --run running

blast bb ls --tag promo --items

# ── 第二阶段（看完第一阶段结果再加，别现在跑）──────────────────────────────
# A：position 定了以后
#   blast bb add $A "按选定定位重写 README 首页" --role implementer --key readme --ref <position 的消息 id>
#   blast bb add $A "审阅 README 首页" --role reviewer --key review --after readme
#   blast bb add $A "录 30 秒演示 GIF" --role human --key demo
#   然后在 .worktrees/$A 里看 diff，合并后：blast bb merged $A
#
# B：audit 出来以后，按优先级逐项加 implementer，同一个 worktree 里要串行（--after）：
#   blast bb add $B "可选 token 鉴权" --role implementer --key auth
#   blast bb add $B "换默认端口或启动时检测冲突" --role implementer --key port --after auth
#   blast bb add $B "Linux systemd 服务 + 去掉写死路径" --role implementer --key linux --after port
#   blast bb add $B "发布到 PyPI，支持 uvx blast" --role implementer --key pypi --after linux
#   blast bb add $B "5 分钟示例仓库" --role implementer --key example --after pypi
#   blast bb add $B "整体审阅" --role reviewer --key review --after example
#
# C：A 的定位和 channels 都有了以后
#   blast bb add $C "起草 Show HN 帖子" --role explorer --key hn --ref $A
#   blast bb add $C "起草中文技术长文提纲（掘金/知乎）" --role explorer --key zh --ref $A
#   blast bb add $C "起草 Reddit / V2EX 帖子" --role explorer --key posts --ref $A
#
# 最后一个任务"推广：发布与反馈"等 A、B 都合并后再 declare：每个渠道一个 human 卡片（发帖由你自己来）。
