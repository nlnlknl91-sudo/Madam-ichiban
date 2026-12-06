# Madam 이찌방 — 고객용 주문 페이지 + 30분 재고 자동 확인

이나리 팀장님이 그대로 받아 쓰실 수 있게 정리한 묶음입니다.
고객은 `https://<계정>.github.io/<저장소>/` 로 열고, 상품이 품절되면 30분 안에 자동으로 `품절`로 바뀝니다.
**피클 티켓은 쓰지 않습니다.** 확인은 GitHub Actions(무료)가 GitHub 서버에서 직접 합니다.

## 들어 있는 것

| 파일 | 하는 일 |
| --- | --- |
| `index.html` | 고객용 페이지. `products.json`을 읽어 목록·상세·색상 선택·복사하기·주문서 이동을 그립니다. |
| `products.json` | 고객에게 보여 줄 상품 목록. 상품마다 원본 `url`이 있으면 재고를 자동으로 따라갑니다. |
| `scripts/sync_stock.py` | 등록된 **모든 상품 주소**의 품절/재입고를 확인해 `products.json`을 고칩니다. |
| `.github/workflows/stock-sync.yml` | 30분마다(`*/30 * * * *`) 위 스크립트를 돌리고, 값이 바뀐 경우에만 커밋·푸시합니다. |
| `deploy.sh` | `index.html`·`products.json`·사진·`scripts/`를 Pages 브랜치(gh-pages)로 올리고 200을 확인합니다. |

## 처음 한 번만: 워크플로우 파일 올리기

GitHub 앱 연결(피클)에는 `workflows` 권한이 없어서 `.github/workflows/stock-sync.yml`을
자동으로 밀어 넣을 수 없습니다. 아래 오류가 그 이유입니다.

```
! [remote rejected] ... (refusing to allow a GitHub App to create or update workflow
`.github/workflows/stock-sync.yml` without `workflows` permission)
```

그래서 이 파일만 GitHub 웹 화면에서 한 번 올립니다. (다른 파일은 `deploy.sh`가 알아서 올립니다.)

1. 내 저장소(예: `https://github.com/<계정>/<저장소>`) → 브랜치를 **main** 으로
2. `Add file` → `Create new file`
3. 파일 이름: `.github/workflows/stock-sync.yml`
4. `stock-sync.yml` 내용을 그대로 붙여넣고 `Commit changes`
5. `Actions` 탭 → `stock-sync` → `Run workflow` 로 한 번 손으로 돌려 확인

이후로는 30분마다 저절로 돕니다. (cron은 **기본 브랜치(main)** 의 워크플로우로 실행되므로
워크플로우는 main에, 실제 페이지와 데이터는 gh-pages에 있습니다. 워크플로우가 gh-pages를
받아 `products.json`을 고치고 그 브랜치로 푸시합니다.)

## 내 저장소에 맞추기

`deploy.sh`는 계정·저장소를 바꿔 끼울 수 있습니다.

```bash
OWNER=<내 계정> REPO=<내 저장소> bash deploy.sh
```

기본값은 `jdcy09211127-dotcom/madam-ichiban` 이라, 그대로 쓰지 않으면 위처럼 넘겨 주세요.

## 상품 추가하기

`products.json`은 배열이고 상품 하나는 이렇게 생겼습니다.

```json
{
  "id": "p_bb63ag251",
  "name": "이세이미야케 바오바오 FOSSETTE (BB63AG251)",
  "price": 1195800,
  "options": {
    "colors": [
      { "name": "MATTE BLACK (no.16)", "image": "p_bb63ag251_c1.jpg", "soldOut": false },
      { "name": "AQUAMARINE (no.74)", "image": "p_bb63ag251_c4.jpg", "soldOut": false }
    ],
    "sizes": []
  },
  "image": "p_bb63ag251_c1.jpg",
  "soldOut": false,
  "url": "https://www.isseymiyake.com/products/bb63ag251",
  "orderUrl": "https://madam.chform.co.kr/Customer/orderForm/268"
}
```

- **`url`**: 상품 원본 주소. **이것만 있으면 어느 사이트든 확인합니다.** 사이트가 10개, 20개로 늘어도
  상품마다 `url`만 넣으면 30분마다 함께 확인합니다.
- **`options.colors[].name`**: 원본 사이트의 색상 이름과 같게 적어 주세요. 일부만 품절이면
  **그 색상만** `soldOut: true`가 되고 상품 전체는 열려 있습니다. (전부 품절일 때만 상품이 막힙니다.)
- **`manual`: true**: 직접 관리하는 상품. 자동 확인이 **덮어쓰지 않습니다.**
  자동으로 따라가게 하려면 이 줄을 지우면 됩니다.
- **`image`**: 저장소 루트에 둔 사진 파일 이름.

## 확인 방법

```bash
# 파일은 그대로 두고 결과만 보기
python3 scripts/sync_stock.py --file products.json --dry-run --verbose

# 실제로 반영
python3 scripts/sync_stock.py --file products.json
```

## 어떻게 확인하나

| 사이트 | 방법 |
| --- | --- |
| Shopify 쇼핑몰 | 호스트의 `/products.json`을 250개씩 받아 한꺼번에(요청 몇 번으로 전부), 상품 수가 적으면 `/products/<handle>.js` |
| 그 밖의 쇼핑몰 | 상품 페이지 HTML의 JSON-LD·`og:availability`·meta, 없으면 `품절`/`在庫なし`/`SOLD OUT`·`カートに入れる` 같은 문구와 색상 이름에 붙은 `(품절)` 표시 |

- 봇 차단(403)·요청 제한(429)·일시 오류가 난 사이트는 **그 상품만 기존 상태를 유지**하고 나머지는 계속 확인합니다.
- 확실하지 않으면 값을 바꾸지 않습니다. 살아 있는 상품을 품절로 막는 쪽이 더 큰 손해라서, 모를 때는 그대로 둡니다.
- 값이 실제로 바뀐 상품이 있을 때만 `products.json`을 커밋합니다. 바뀐 게 없으면 커밋도 없습니다.
