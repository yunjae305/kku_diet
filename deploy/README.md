# 오라클 클라우드 이전 (Render → 168.110.2.65)

윤재 님 서버: 오라클 프리티어 `ainews-micro` (도쿄, `VM.Standard.E2.1.Micro` 1 OCPU · 1GB RAM · Ubuntu 24.04, 사용자 `ubuntu`, 공인 IP `168.110.2.65`)

Render 무료 플랜은 15분 유휴 시 슬립이라 `cron-job.org` 로 계속 깨워야 했지만, 오라클 서버는 24시간 켜져 있어 크론 잡이 필요 없습니다.

## 구조

```
카카오톡 → 카카오 i 오픈빌더 스킬
        → https://168.110.2.65.sslip.io   (Caddy, 80·443, Let's Encrypt 자동 HTTPS)
        → http://127.0.0.1:5000           (gunicorn, kku-diet.service)
        → app.py (Flask) → 생활관 크롤러 / MongoDB Atlas(kku_diet)
```

- `deploy/kku-diet.service` — systemd 유닛(`ubuntu` 계정, `/home/ubuntu/kku_diet`, venv의 gunicorn)
- `deploy/Caddyfile` — 도메인 → `reverse_proxy 127.0.0.1:5000`, HTTPS 자동 발급·갱신
- `deploy/setup_oracle.sh` — 설치 스크립트(멱등, 여러 번 실행 가능)
- `deploy/.env.example` — `.env` 템플릿

`app.py`·`Procfile`·`build.sh` 등 Render용 파일은 그대로 두었습니다(Render 롤백 대비).

## 0. 사전 준비 (사람이 콘솔에서 해야 하는 것)

| # | 위치 | 할 일 |
|---|---|---|
| 1 | 오라클 콘솔 → Networking → VCN `ainews-vcn` → Default Security List | ~~인바운드 TCP 80, 443 추가~~ **2026-12-01 완료**(`0.0.0.0/0 → TCP 80`, `TCP 443` 2건, 설명 `kku_diet HTTPS (Caddy, Let's Encrypt) + Kakao chatbot skill`). 다만 이 상태에서 바깥에서 80·443이 아직 **타임아웃**이었고 22번은 정상 응답 → 인스턴스 OS 방화벽(iptables)이 막고 있는 것으로 보임. `setup_oracle.sh` 가 연다. |
| 2 | MongoDB Atlas → Network Access | 이 서버 공인 IP `168.110.2.65/32` 추가(또는 기존 Render용 규칙 유지). 없으면 `pymongo` 연결이 타임아웃 나고 `기숙사 등록`·`오늘학식` 이 실패합니다. |
| 3 | Render 대시보드 → `kku-diet` → Environment | `MONGODB_URI` 값 복사(서버 `.env` 로 옮길 것). 키 목록: `MONGODB_URI`, 필요 시 `RECOMMEND_INTRO`·`DISCORD_WEBHOOK_*` |
| 4 | 카카오 i 오픈빌더 | 스킬 URL을 새 도메인으로 교체 + **배포** (아래 4번) |

## 1. 서버에 올리기

```bash
# 서버 SSH 접속 후
git clone https://github.com/yunjae305/kku_diet.git
cd kku_diet
cp deploy/.env.example .env
chmod 600 .env
nano .env                 # MONGODB_URI 채우기
sudo bash deploy/setup_oracle.sh
```

- 도메인을 직접 붙였다면: `sudo bash deploy/setup_oracle.sh --domain chat.example.com`
  (DNS A 레코드가 `168.110.2.65` 를 가리켜야 인증서가 발급됩니다)
- 앱만 먼저 확인하고 싶으면: `sudo bash deploy/setup_oracle.sh --skip-caddy`
- 이미 clone 한 저장소를 업데이트할 때: `cd ~/kku_diet && git pull && sudo bash deploy/setup_oracle.sh`

## 2. 확인

```bash
curl -s http://127.0.0.1:5000/health          # OK
curl -s https://168.110.2.65.sslip.io/health  # OK  ← 외부에서도 한 번
systemctl status kku-diet
journalctl -u kku-diet -n 50 --no-pager
```

카카오 스킬은 POST라 브라우저로는 확인이 안 됩니다. 아래처럼 실제 요청을 한 번 보내면 응답 JSON 이 보입니다.

```bash
curl -s -X POST https://168.110.2.65.sslip.io/api/diet \
  -H 'Content-Type: application/json' \
  -d '{"userRequest":{"utterance":"오늘학식","user":{"id":"test-user"}}}'
```

- `기숙사 등록이 필요합니다` → 서버·DB 정상(등록 안 된 테스트 사용자라서 나오는 정상 응답)
- `사용자 정보를 확인할 수 없습니다` / 500 → `MONGODB_URI` 또는 Atlas allowlist 문제

## 3. 왜 워커가 1개인가

`app.py` 는 주간 식단표 이미지를 프로세스 메모리(`_img_cache`)에만 캐시하고, `/api/weekly` 가 만든 키를 `/api/weekly_image/<key>` 로 다시 받아갑니다. gunicorn 워커를 2개 띄우면 두 요청이 서로 다른 워커로 가서 404(`이미지를 찾을 수 없습니다`)가 절반 확률로 납니다.

그래서 유닛은 `--workers 1 --threads 4` 로 동시성을 확보합니다(1GB 서버에 2워커는 메모리도 빠듯). 워커를 늘리려면 캐시를 Redis·DB 같은 공유 저장소로 바꾼 뒤에 하세요. `deploy/kku-diet.service` 의 `KKU_DIET_WORKERS` 로 조정할 수 있습니다.

## 4. 카카오 i 오픈빌더 스킬 URL 교체

`https://chatbot.kakao.com` → 봇 **오늘의 학식**(bot id `69ae594dd74145796c8257ea`) → 스킬 → 스킬 목록에서 아래 7개 스킬의 URL 을 `https://kku-diet.onrender.com` → `https://168.110.2.65.sslip.io` 로 변경합니다. 커스텀 헤더는 모두 비어 있어 URL만 바꾸면 됩니다.

**URL 을 고친 뒤 상단 "배포"를 눌러야 실제 카카오톡에 반영됩니다.**

| 스킬 | 현재 URL | 사용 중인 블록 |
|---|---|---|
| 식단_조회_스킬 | `/api/diet` | 오늘학식, 내일학식 |
| 이번주학식_조회 | `/api/weekly` | 이번주학식 |
| 해오름등록 | `/api/register/haeoreum` | 해오름학사등록 |
| 모시래등록 | `/api/register/mosirae` | 모시래학사등록 |
| 내정보조회 | `/api/myinfo` | 내정보 |
| 설정 | `/api/settings` | 설정 |
| 쿠팡핫딜추천 | `/api/recommend` | 기숙사필수템 |

시나리오 구성: 기본 시나리오(웰컴·폴백·탈출 블록) + 시나리오 01(위 8블록). 02·03은 비어 있습니다.

챗봇 관리자센터 왼쪽 "오류 내역"이 **카카오톡 채널로 스킬 오류 알림을 수신 중**으로 설정돼 있어, 컷오버 중에는 오류 알림이 채널로 갈 수 있습니다.

이미지 응답(`simpleImage`)의 `imageUrl` 은 앱이 `request.host_url` 로 만들기 때문에 스킬 URL을 바꾸면 자동으로 새 도메인으로 나갑니다. 별도 수정이 필요 없습니다.

카카오 채널 관리자센터의 커스텀 메뉴에서 **URL 연결**로 쓰는 `/go/coupang` 도 `https://168.110.2.65.sslip.io/go/coupang` 으로 바꿉니다.

## 5. 정리(정상 동작 확인 후)

1. `cron-job.org` → `https://kku-diet.onrender.com/health` 잡 **삭제** (오라클 서버는 잠들지 않습니다)
2. Render 대시보드 → `kku-diet` → **Suspend** (지우지 말고 남겨 두면 롤백이 쉽습니다)
3. GitHub Actions `.github/workflows/daily.yml`(디스코드 알림 07:25)은 Render와 무관하게 계속 돌아갑니다. 옮길 필요 없습니다.

## 6. 롤백

1. 오픈빌더 스킬 URL 을 `https://kku-diet.onrender.com/...` 로 되돌리기
2. Render → `kku-diet` → Resume
3. `cron-job.org` 잡 다시 켜기
4. 서버에서 `sudo systemctl disable --now kku-diet caddy`

RSS(실제 값) / 디스크:
```bash
free -h; df -h /; systemctl status kku-diet --no-pager | head -5
```

## 7. 문제 해결

| 증상 | 확인 |
|---|---|
| `https://…/health` 타임아웃 | 오라클 Security List 80·443 / **인스턴스 iptables(`sudo iptables -L INPUT -n -v`)** / `ufw status` / `journalctl -u caddy` |
| 인증서 발급 실패 | 도메인 A 레코드, 80·443 외부 개방, Let's Encrypt rate limit(같은 도메인 반복 실패) |
| 502 Bad Gateway | `systemctl status kku-diet`, `journalctl -u kku-diet -n 50` |
| `기숙사 등록 완료!` 안 나옴 | Atlas allowlist(`168.110.2.65/32`), `MONGODB_URI` |
| 식단이 안 나옴 | `curl -s -o /dev/null -w '%{http_code}' https://dorm.kku.ac.kr` (학교 사이트 차단/개편 여부) |
| 주간 이미지 404 | 워커가 2개 이상인지 확인(위 3번) |
| 메모리 부족(OOM) | `free -h`, `journalctl -k | grep -i oom`, 스왑 확인(`swapon --show`) |

## 8. 쿠팡 추천 상품 자동 갱신 (타이머)

`기숙사필수템`(`/api/recommend`)과 `/go/coupang` 은 `refresh_coupang_ads.py` 가 쿠팡 파트너스 Open API로 찾은 상품(`source: "coupang_api"`)을 먼저 보여줍니다. 자동 상품이 하나도 없을 때만 `ads.json` 수동 상품으로 돌아갑니다.

- `deploy/kku-coupang-refresh.service` — oneshot, `ubuntu` 계정, venv 파이썬으로 스크립트 한 번 실행
- `deploy/kku-coupang-refresh.timer` — 매일 07:40 KST(+최대 10분 랜덤 지연), 꺼져 있다 켜지면 놓친 실행을 한 번 따라잡음
- `.env` 에 `COUPANG_ACCESS_KEY`, `COUPANG_SECRET_KEY` 필요(`COUPANG_PARTNER_ID` 는 상품 링크에 이미 들어 있어 코드에서 쓰지 않음). 가격 상한은 `COUPANG_MAX_PRICE`(기본 `20000`)
- 실행 한 번에 API 호출은 키워드 수(12회, 최대 15회)만큼, 2초 간격. 오류(429·401·403, `rCode` ≠ 0, 타임아웃 등)가 나면 재시도 없이 그 자리에서 멈춥니다.
- 오류로 멈췄거나 10개 미만만 모였으면 기존 자동 상품을 비활성화하지 않습니다(모은 것만 덮어씀). 정상 실행이면 이번에 안 나온 자동 상품은 `active: false` 로 바뀝니다(삭제 아님).

```bash
# 설치(한 번만)
sudo cp deploy/kku-coupang-refresh.service deploy/kku-coupang-refresh.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kku-coupang-refresh.timer
systemctl list-timers kku-coupang-refresh.timer

# 지금 바로 한 번 갱신 + 결과 확인
sudo systemctl start kku-coupang-refresh.service
journalctl -u kku-coupang-refresh -n 40 --no-pager
```

**쿠팡 API는 계정 단위로 시간당 약 30회를 넘기면 24시간 정지되고, 정지가 3번 쌓이면 영구 차단됩니다.** 수동 실행은 1시간에 한 번만 하세요(한 번에 12회 호출). 키워드는 `refresh_coupang_ads.py` 의 `KEYWORDS` 에서 바꿉니다(15개 이하, 공백 없는 한 단어).

`python seed_ads.py`·`add_ad.py` 는 수동 상품만 동기화하므로 자동 상품을 지우지 않습니다.
