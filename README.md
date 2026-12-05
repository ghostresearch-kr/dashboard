# GhostResearch Dashboard

한국 증시 수급 지표와 GhostResearch 커버리지를 보여주는 공개 대시보드입니다.

- 사이트 파일: `docs/index.html` (내 PC의 `supply-dashboard.html`과 같은 파일)
- 데이터: `build_data.py`가 평일 하루 5번 자동으로 수집해 `docs/data/`에 저장합니다.
- 자동 실행 설정: `.github/workflows/update.yml`

## 자주 하는 일

**커버리지 종목·등급 바꾸기**
`docs/index.html`의 `COV_DEFAULT` 목록을 고쳐서 저장(Commit)하면 몇 분 안에 데이터를 새로 받고 사이트에 반영됩니다.

**지금 바로 데이터 새로 받기**
Actions 탭 → `데이터 업데이트 & 사이트 배포` → `Run workflow`

본 자료는 투자 권유가 아니며, 투자 판단의 책임은 투자자 본인에게 있습니다.
