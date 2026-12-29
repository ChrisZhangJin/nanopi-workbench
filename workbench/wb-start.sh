#!/usr/bin/env bash
# wb-start.sh — 启动 / 停止一次真实的 workbench E/V 常驻运行（resident_setup.py 的薄封装）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SETUP="$SCRIPT_DIR/resident_setup.py"
FIXTURES="$SCRIPT_DIR/fixtures"
RUNS_DIR="${WB_RUNS_DIR:-$SCRIPT_DIR/../../workbench-runs}"
HOST="${WB_HOST:-127.0.0.1}"
NAME_RE='^[a-z0-9][a-z0-9_-]{0,63}$'

# 安全: 不让外部的 webhook / 管理员 token 进入运行环境，也不沿用替代 docker（可能没有隔离）
unset WB_LARK_WEBHOOK_URL WB_ADMIN_TOKEN WB_DOCKER

usage() {
  cat <<'EOF'
用法:
  ./wb-start.sh <任务名>         启动一次 E/V 运行（固件: fixtures/<任务名>/）
  ./wb-start.sh stop <任务名>    停止该任务的运行进程（数据保留）
  ./wb-start.sh stop <任务名> --force  收尾未结束（wrapup_pending）时仍然停止
  ./wb-start.sh -h               显示本帮助

启动后直接运行（绝对路径，任意目录均可）:
  <根目录>/E/run.sh   终端 1（E）
  <根目录>/V/run.sh   终端 2（V）

环境变量:
  WB_HOST       服务绑定与 URL 的主机（默认 127.0.0.1；局域网访问时设为本机局域网地址）
  WB_RUNS_DIR   运行根目录（默认仓库同级目录 workbench-runs）
  WB_MODEL_E    E 终端的 nanopi --model（可选）
  WB_MODEL_V    V 终端的 nanopi --model（可选）
  WB_WORKFLOW   工作流（须在 workbench.py 的 WORKFLOWS 中登记）；未设时取 fixture.json 的 "workflow"，再默认 flywheel-v1

  WB_DELEGATION         监控委托的权限表（可选；非空即启用，相对路径以当前目录为准；会调用模型并产生费用）

  WB_EXPERIENCE         带入新运行的经验交接包（handoff.py export 的输出；可选，需 flywheel-v2 或 v3）
  WB_EXPERIENCE_SHA256  你审阅过的交接包文件的 SHA-256（须与 WB_EXPERIENCE 同时给出）

容器启动命令（只打印 docker run，不执行；空值视为未设，相对路径以当前目录为准）:
  WB_CONTAINER_IMAGE        镜像（默认 claude_sandbox:3.2-rc-rust，不会拉取）
  WB_CONTAINER_NANOPI       nanopi 程序（默认在 PATH 中查找 nanopi）
  WB_CONTAINER_ACCOUNTS     含 accounts.toml（及可选 accounts/）的目录（默认 ~/.nanopi）
  WB_CONTAINER_DOCKER_SOCK  docker 套接字，只挂载给 V（默认 /var/run/docker.sock）
  WB_CONTAINER_CONFIG_E     复制到 E 容器主目录的 config.toml（无默认值）
  WB_CONTAINER_CONFIG_V     复制到 V 容器主目录的 config.toml（无默认值）
  WB_CONTAINER_MCP_V        复制到 V 容器主目录的 mcp.json（无默认值）

任务名须匹配 ^[a-z0-9][a-z0-9_-]{0,63}$
EOF
}

die() {
  echo "错误: $*" >&2
  exit 1
}

check_name() {
  [[ "$1" =~ $NAME_RE ]] || die "任务名非法: '$1'（须匹配 ^[a-z0-9][a-z0-9_-]{0,63}\$）"
}

# 输出 任务 <name> 下仍在运行（存在 pids 文件）的根目录，取最新的一个；没有则返回 1
active_root() {
  local name="$1" d base found=()
  shopt -s nullglob
  for d in "$RUNS_DIR"/*; do
    base="$(basename "$d")"
    if [[ "$base" =~ ^${name}(-[0-9]{8}-[0-9]{6})?$ ]] && [[ -f "$d/pids" ]]; then
      found+=("$d")
    fi
  done
  shopt -u nullglob
  (( ${#found[@]} > 0 )) || return 1
  printf '%s\n' "${found[@]}" | sort | tail -n 1
}

# 容器设置中的相对路径以调用目录为准（启动时会切换目录）；空值视为未设
absolute_container_settings() {
  local var value
  for var in WB_CONTAINER_{ACCOUNTS,DOCKER_SOCK,CONFIG_E,CONFIG_V,MCP_V}; do
    value="${!var:-}"
    if [[ -n "$value" && "$value" != /* ]]; then export "$var=$PWD/$value"; fi
  done
  value="${WB_CONTAINER_NANOPI:-nanopi}"
  # 不含 / 的名称在 PATH 中查找；PATH 里可能有相对目录
  if [[ "$value" != */* ]]; then value="$(type -P -- "$value")" || return 0; fi
  [[ "$value" == /* ]] || value="$PWD/$value"
  export WB_CONTAINER_NANOPI="$value"
}

do_start() {
  local name="$1"
  check_name "$name"

  command -v python3 >/dev/null 2>&1 || die "未找到 python3"
  [[ -f "$SETUP" ]] || die "找不到 $SETUP"
  command -v nanopi >/dev/null 2>&1 || die "未在 PATH 中找到 nanopi"

  # 固件校验: 缺失项逐项说明
  local fx="$FIXTURES/$name"
  [[ -d "$fx" ]] || die "固件不存在: $fx（请创建 fixtures/$name/，含 TASK.md、fixture.json、repo/ 或 git source）"
  local missing=()
  [[ -f "$fx/TASK.md" ]] || missing+=("TASK.md")
  [[ -f "$fx/fixture.json" ]] || missing+=("fixture.json")
  [[ -d "$fx/repo" ]] || grep -qs '"source"' "$fx/fixture.json" || missing+=("repo/")
  if (( ${#missing[@]} > 0 )); then
    die "固件 $name 缺少: ${missing[*]}"
  fi
  # 成功时输出该固件要用的 runner 镜像；占位 TASK.md 一律拒绝启动
  local info=""
  if ! info="$(cd "$SCRIPT_DIR" && python3 -B -c '
import sys, codetask, runner_code
try:
    spec = codetask.load_fixture(sys.argv[1])
except Exception as e:
    print(e)
    sys.exit(1)
if codetask.PLACEHOLDER_MARK in spec["task"]:
    print("TASK.md 仍是占位内容：写入真实需求并删除含 " + codetask.PLACEHOLDER_MARK + " 的行后再启动")
    sys.exit(1)
skipped = spec.get("skipped")
if skipped:
    print("注意: 快照跳过了非文本文件: " + ", ".join(s["path"] for s in skipped[:10]), file=sys.stderr)
print(runner_code.settings(spec.get("runner"))["image"])' "$name")"; then
    die "固件校验失败 ($name): $info"
  fi
  local image="$info"

  # 工作流: WB_WORKFLOW > fixture.json 的 "workflow" > flywheel-v1；未登记的名称在启动前拒绝
  local workflow=""
  if ! workflow="$(cd "$SCRIPT_DIR" && python3 -B -c '
import sys, resident_setup
try:
    print(resident_setup.pick_workflow(sys.argv[1]))
except ValueError as e:
    print(e)
    sys.exit(1)' "$name")"; then
    die "工作流无效: $workflow"
  fi

  # docker 与本地镜像（不会拉取）
  if ! (cd "$SCRIPT_DIR" && python3 -B -c 'import sys, runner_code
sys.exit(0 if runner_code.docker_available(sys.argv[1]) else 1)' "$image" >/dev/null 2>&1); then
    die "docker 不可用，或镜像 $image 不在本地（脚本不会拉取或构建镜像；请先 docker info / docker image inspect $image；git 镜像构建方法见 runner_image/Dockerfile）"
  fi

  mkdir -p "$RUNS_DIR"
  RUNS_DIR="$(cd "$RUNS_DIR" && pwd)"
  local act=""
  if act="$(active_root "$name")"; then
    die "任务 $name 已有运行在 $act；请先停止: ./wb-start.sh stop $name"
  fi

  local root="$RUNS_DIR/$name"
  if [[ -e "$root" ]]; then
    # 旧运行已停止: 使用带时间戳的新目录，不复用旧账本
    root="$RUNS_DIR/$name-$(date +%Y%m%d-%H%M%S)"
    [[ -e "$root" ]] && die "目录已存在: $root，请稍后重试"
    echo "注意: $RUNS_DIR/$name 为已停止的旧运行，本次使用新目录（不复用旧账本）: $root"
  fi

  local args=(--root "$root" --host "$HOST" --fixture "$name" --workflow "$workflow")
  if [[ -n "${WB_MODEL_E:-}" ]]; then args+=(--model-e "$WB_MODEL_E"); fi
  if [[ -n "${WB_MODEL_V:-}" ]]; then args+=(--model-v "$WB_MODEL_V"); fi
  if [[ -n "${WB_EXPERIENCE:-}" ]]; then
    local bundle="$WB_EXPERIENCE"
    [[ "$bundle" == /* ]] || bundle="$PWD/$bundle"  # 下面会切换目录
    args+=(--import-experience "$bundle")
  fi
  if [[ -n "${WB_EXPERIENCE_SHA256:-}" ]]; then args+=(--import-sha256 "$WB_EXPERIENCE_SHA256"); fi

  if [[ -n "${WB_DELEGATION:-}" ]]; then
    local table="$WB_DELEGATION"
    [[ "$table" == /* ]] || table="$PWD/$table"
    args+=(--delegation "$table")
  fi

  absolute_container_settings
  local out=""
  if ! out="$(cd "$SCRIPT_DIR" && python3 -B "$SETUP" "${args[@]}" 2>&1)"; then
    echo "$out" >&2
    die "resident_setup.py 启动失败（输出见上）"
  fi

  local dash launch_e launch_v
  dash="$(sed -n 's/^dashboard: *//p' <<<"$out")"
  launch_e="$(awk '/^launch E/ {getline; sub(/^ +/, ""); print; exit}' <<<"$out")"
  launch_v="$(awk '/^launch V/ {getline; sub(/^ +/, ""); print; exit}' <<<"$out")"
  if [[ -z "$dash" || -z "$launch_e" || -z "$launch_v" ]]; then
    die "无法从 resident_setup.py 输出解析启动命令；请检查 $root"
  fi

  printf '#!/usr/bin/env bash\n%s\n' "$launch_e" > "$root/E/run.sh"
  printf '#!/usr/bin/env bash\n%s\n' "$launch_v" > "$root/V/run.sh"
  chmod 755 "$root/E/run.sh" "$root/V/run.sh"

  echo "已启动: 任务 $name  工作流 $workflow  根目录 $root"
  echo "终端 1 (E): $root/E/run.sh"
  echo "终端 2 (V): $root/V/run.sh"
  echo "Dashboard: $dash"
  if [[ -n "${WB_DELEGATION:-}" ]]; then
    echo "监控委托: 代理人用 $root/env/delegate.env；senator 日志 $root/senate.log（senate.py 结束后不会自动重启）"
  fi
  echo "观察者 token: 运行 cat $root/observer.token 获取（脚本不打印 token 值）"
  awk '/^container [EV] \(docker run\):$/ {print; getline; print} /^container [EV]: not generated: / {print}' <<<"$out"
  grep '^WARNING' <<<"$out" || true
  echo "停止: ./wb-start.sh stop $name"
}

do_stop() {
  local name="$1"
  check_name "$name"
  local act=""
  act="$(active_root "$name")" || die "任务 $name 没有运行中的记录（无 pids 文件），无需停止；运行目录: $RUNS_DIR/$name"
  python3 -B "$SETUP" --stop "$act" "${@:2}"
}

case "${1:-}" in
  -h|--help)
    usage
    exit 0
    ;;
  "")
    usage >&2
    exit 2
    ;;
  stop)
    [[ $# -eq 2 || ($# -eq 3 && "$3" == "--force") ]] || die "用法: ./wb-start.sh stop <任务名> [--force]"
    do_stop "${@:2}"
    ;;
  *)
    [[ $# -eq 1 ]] || die "用法: ./wb-start.sh <任务名>（或 stop <任务名> / -h）"
    do_start "$1"
    ;;
esac
