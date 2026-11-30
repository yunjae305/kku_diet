#!/usr/bin/env bash
#
# kku_diet — 오라클 클라우드 프리티어(우분투 24.04) 이전 스크립트
#
#   git clone https://github.com/yunjae305/kku_diet.git
#   cd kku_diet
#   cp deploy/.env.example .env   # 그리고 MONGODB_URI 채우기 (에디터로 직접)
#   sudo bash deploy/setup_oracle.sh
#
# 하는 일
#   1) 파이썬 venv + requirements.txt 설치
#   2) 한글 폰트(fonts-nanum, fonts-nanum-extra) 설치 — 주간 식단표 이미지 생성용
#   3) Caddy 설치(공식 저장소) + deploy/Caddyfile 배치 → Let's Encrypt 자동 HTTPS
#   4) 방화벽(ufw/iptables) 22·80·443 허용
#   5) systemd 유닛 등록 → gunicorn 상시 실행(127.0.0.1:5000)
#   6) /health 로컬·외부 헬스체크
#
# 옵션
#   --domain <도메인>   Caddy가 받을 주소 (기본 168.110.2.65.sslip.io)
#   --app-dir <경로>    설치 경로 (기본 /home/ubuntu/kku_diet)
#   --user <계정>       실행 계정 (기본 ubuntu)
#   --no-swap           스왑 파일 생성 건너뛰기 (기본: 스왑 없고 RAM<1.5GB면 1GB 생성)
#   --skip-caddy        HTTPS 설정 건너뛰기 (앱만 띄워볼 때)
#
# 여러 번 실행해도 안전합니다(멱등).

set -euo pipefail

ORIG_ARGS=("$@")   # sudo 재실행 때 원래 옵션을 그대로 넘기기 위해 보관

APP_USER="${APP_USER:-ubuntu}"
APP_DIR="${APP_DIR:-/home/${APP_USER}/kku_diet}"
DOMAIN="${DOMAIN:-168.110.2.65.sslip.io}"
SERVICE_NAME="kku-diet"
CREATE_SWAP=1
SETUP_CADDY=1

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(dirname "$SCRIPT_DIR")"   # deploy/ 의 부모 = 저장소 루트

say()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m[주의] %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m[중단] %s\033[0m\n' "$*" >&2; exit 1; }

show_help() {   # 파일 맨 위의 주석 블록을 그대로 도움말로 사용
  local first=1 line
  while IFS= read -r line; do
    case "$line" in '#!'*) if [ "$first" -eq 1 ]; then first=0; continue; fi ;; esac
    [ "${line:0:1}" = "#" ] || break
    line="${line#\#}"; line="${line# }"
    printf '%s\n' "$line"
  done < "${BASH_SOURCE[0]}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --domain)    DOMAIN="${2:?--domain 값이 필요합니다}"; shift 2 ;;
    --app-dir)   APP_DIR="${2:?--app-dir 값이 필요합니다}"; shift 2 ;;
    --user)      APP_USER="${2:?--user 값이 필요합니다}"; shift 2 ;;
    --no-swap)   CREATE_SWAP=0; shift ;;
    --skip-caddy) SETUP_CADDY=0; shift ;;
    -h|--help)   show_help; exit 0 ;;
    *) die "알 수 없는 옵션: $1" ;;
  esac
done

# ---------- 0. root 확인 ----------
if [ "$(id -u)" -ne 0 ]; then
  say "sudo 로 다시 실행합니다"
  exec sudo bash "${BASH_SOURCE[0]}" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
fi

command -v apt-get >/dev/null || die "apt-get 이 없습니다. 우분투 24.04 서버에서 실행하세요."
id -u "$APP_USER" >/dev/null 2>&1 || die "실행 계정이 없습니다: $APP_USER (--user 로 지정)"
[ -f "$SRC_DIR/app.py" ] || die "$SRC_DIR 에서 app.py 를 찾지 못했습니다. 저장소 루트에서 실행하세요."

# ---------- 1. 코드 배치 ----------
say "코드 위치 확인: $APP_DIR"
if [ ! -d "$APP_DIR" ]; then
  mkdir -p "$(dirname "$APP_DIR")"
  cp -a "$SRC_DIR" "$APP_DIR"
elif [ -d "$APP_DIR/.git" ]; then
  if [ "$(cd "$APP_DIR" && pwd -P)" != "$(cd "$SRC_DIR" && pwd -P)" ]; then
    git -C "$APP_DIR" pull --ff-only || warn "git pull 실패 — 기존 체크아웃을 그대로 사용합니다"
  fi
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR"

# ---------- 2. .env 확인 ----------
if [ ! -f "$APP_DIR/.env" ]; then
  cat <<EOF

$(printf '\033[1;31m[중단] %s/.env 가 없습니다.\033[0m' "$APP_DIR")

app.py 는 MongoDB Atlas 의 kku_diet.users 컬렉션에 사용자별 기숙사를 저장합니다.
아래처럼 만들고 MONGODB_URI 를 채운 뒤 이 스크립트를 다시 실행하세요.

  cp $APP_DIR/deploy/.env.example $APP_DIR/.env
  chmod 600 $APP_DIR/.env
  nano $APP_DIR/.env        # MONGODB_URI=<mongodb+srv://...>

MONGODB_URI 값은 Render 대시보드의 kku-diet → Environment 에서 복사할 수 있습니다.
Render 없이 Atlas 콘솔에서 직접 발급해도 됩니다.

그리고 MongoDB Atlas → Network Access 에 이 서버의 공인 IP 를 추가해야 합니다.
(예: 168.110.2.65/32 를 allowlist 에 추가)

EOF
  exit 1
fi
chown "$APP_USER:$APP_USER" "$APP_DIR/.env"
chmod 600 "$APP_DIR/.env"
if ! grep -q '^MONGODB_URI=..*' "$APP_DIR/.env"; then
  warn ".env 에 MONGODB_URI 가 비어 있습니다. 앱은 뜨지만 사용자 조회가 실패합니다."
fi

# ---------- 3. 패키지 ----------
say "apt 패키지 설치 (파이썬·한글폰트·방화벽 도구)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-pip \
  fonts-nanum fonts-nanum-extra \
  ca-certificates curl gnupg ufw

# ---------- 4. Caddy ----------
if [ "$SETUP_CADDY" -eq 1 ]; then
  say "Caddy 설치"
  if ! command -v caddy >/dev/null; then
    apt-get install -y --no-install-recommends caddy 2>/dev/null || true
  fi
  if ! command -v caddy >/dev/null; then
    say "우분투 저장소에 없어 Caddy 공식 저장소를 추가합니다"
    apt-get install -y --no-install-recommends debian-keyring debian-archive-keyring apt-transport-https
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
      | gpg --batch --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
      > /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -y
    apt-get install -y caddy
  fi
  command -v caddy >/dev/null || die "Caddy 설치에 실패했습니다."
  caddy version
fi

# ---------- 5. 스왑(선택) ----------
MEM_MB=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)
if [ "$CREATE_SWAP" -eq 1 ] && [ -z "$(swapon --show --noheadings 2>/dev/null)" ] && [ "$MEM_MB" -lt 1500 ]; then
  say "RAM ${MEM_MB}MB — 1GB 스왑 파일을 만듭니다 (주간 이미지 생성 대비)"
  fallocate -l 1G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=1024
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# ---------- 6. 파이썬 환경 ----------
say "가상환경 및 의존성 설치"
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
  sudo -u "$APP_USER" python3 -m venv "$APP_DIR/.venv"
fi
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install --upgrade pip wheel >/dev/null
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

# ---------- 7. 방화벽 ----------
# 실제 차단은 오라클 콘솔의 VCN Security List(클라우드 방화벽)에서 먼저 일어납니다.
# 여기서는 OS 방화벽만 맞춥니다.
say "OS 방화벽 규칙 (22, 80, 443)"
if command -v ufw >/dev/null; then
  ufw allow 22/tcp   >/dev/null 2>&1 || true
  ufw allow 80/tcp   >/dev/null 2>&1 || true
  ufw allow 443/tcp  >/dev/null 2>&1 || true
  ufw --force enable >/dev/null 2>&1 || warn "ufw 활성화 실패 — iptables 규칙으로 대체합니다"
  ufw status | sed -n '1,12p' || true
fi
# ufw 가 없거나 실패한 경우를 위해 iptables 에도 허용 규칙을 넣습니다.
if command -v iptables >/dev/null; then
  iptables -C INPUT -p tcp --dport 80  -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport 80  -j ACCEPT
  iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -p tcp --dport 443 -j ACCEPT
  if command -v netfilter-persistent >/dev/null; then
    netfilter-persistent save >/dev/null 2>&1 || true
  elif [ -d /etc/iptables ]; then
    iptables-save > /etc/iptables/rules.v4 || true
  fi
fi

# ---------- 8. systemd 유닛 ----------
say "systemd 유닛 등록: $SERVICE_NAME"
sed -e "s#^User=.*#User=${APP_USER}#" \
    -e "s#^Group=.*#Group=${APP_USER}#" \
    -e "s#^WorkingDirectory=.*#WorkingDirectory=${APP_DIR}#" \
    -e "s#^EnvironmentFile=.*#EnvironmentFile=-${APP_DIR}/.env#" \
    -e "s#/home/ubuntu/kku_diet#${APP_DIR}#g" \
    "$SCRIPT_DIR/kku-diet.service" > "/etc/systemd/system/${SERVICE_NAME}.service"
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null
systemctl restart "$SERVICE_NAME"

# ---------- 9. Caddy 설정 ----------
if [ "$SETUP_CADDY" -eq 1 ]; then
  say "Caddy 설정 배치 (도메인: $DOMAIN)"
  mkdir -p /etc/caddy
  sed "s/168\.110\.2\.65\.sslip\.io/${DOMAIN}/g" "$SCRIPT_DIR/Caddyfile" > /etc/caddy/Caddyfile
  if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile 2>&1 | tail -3; then
    die "Caddyfile 검증 실패 — /etc/caddy/Caddyfile 을 확인하세요."
  fi
  systemctl enable caddy >/dev/null 2>&1 || true
  systemctl restart caddy
fi

# ---------- 10. 헬스체크 ----------
say "앱 헬스체크 (127.0.0.1:5000/health)"
APP_OK=0
for _ in $(seq 1 20); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' -m 3 http://127.0.0.1:5000/health || true)" = "200" ]; then
    APP_OK=1; echo "OK — gunicorn 이 응답합니다"; break
  fi
  sleep 2
done
if [ "$APP_OK" -eq 0 ]; then
  warn "로컬 /health 가 응답하지 않습니다. 로그를 확인하세요:"
  journalctl -u "$SERVICE_NAME" --no-pager -n 40
fi

if [ "$SETUP_CADDY" -eq 1 ] && [ "$APP_OK" -eq 1 ]; then
  say "외부 HTTPS 확인 (https://$DOMAIN/health) — 인증서 발급에 최대 1~2분 걸립니다"
  HTTPS_OK=0
  for i in $(seq 1 30); do
    code=$(curl -s -o /dev/null -w '%{http_code}' -m 8 "https://$DOMAIN/health" || true)
    if [ "$code" = "200" ]; then
      HTTPS_OK=1; echo "OK — HTTPS 200"; break
    fi
    sleep 4
  done
  if [ "$HTTPS_OK" -eq 0 ]; then
    warn "외부 HTTPS 확인 실패 (마지막 코드: ${code:-없음})"
    cat <<EOF

확인할 것:
  • 오라클 콘솔 → Networking → VCN(ainews-vcn) → Security List 에
    인바운드 TCP 80, 443 (0.0.0.0/0) 규칙이 있는지
  • DNS: getent hosts $DOMAIN 결과가 이 서버 공인 IP 인지
  • Caddy 로그: journalctl -u caddy -n 60 --no-pager
EOF
  fi
fi

# ---------- 11. 요약 ----------
say "설치 완료 요약"
cat <<EOF
  앱 경로      : $APP_DIR
  실행 계정    : $APP_USER
  프로세스     : systemctl status $SERVICE_NAME   (로그: journalctl -u $SERVICE_NAME -f)
  로컬 주소    : http://127.0.0.1:5000/health
  외부 주소    : $( [ "$SETUP_CADDY" -eq 1 ] && echo "https://$DOMAIN" || echo "(--skip-caddy 로 건너뜀)" )
  카카오 스킬  : https://$DOMAIN/api/diet  (오픈빌더 스킬 URL 을 이 주소로 교체)

남은 일(체크리스트는 deploy/README.md):
  1. (완료됨 2026-12-01) 오라클 VCN Security List 인바운드 TCP 80·443
  2. MongoDB Atlas Network Access 에 이 서버 공인 IP 추가
  3. 카카오 i 오픈빌더 스킬 URL 을 새 도메인으로 변경 → 오른쪽 위 "배포" 클릭
  4. 정상 동작 확인 후 cron-job.org 의 kku-diet.onrender.com/health 잡 삭제
  5. Render 의 kku-diet 서비스 정지(필요하면 suspend)
EOF
