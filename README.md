# TileLedger

[简体中文](README.zh-CN.md) · [Setup and backups](docs/operations.md) · [MIT](LICENSE)

**From square metres to delivered boxes.** TileLedger is a self-hosted inventory and sales app for tile retailers. Estimate quantities, reserve matching batches, record partial deliveries and see which orders still need payment. The interface is in Simplified Chinese, with prices in CNY.

![TileLedger dashboard showing orders, stock and payments in a sample store](docs/images/dashboard.png)

## Run locally

Install Docker with Compose v2 or later. From the project directory run

```sh
./start.sh
```

Open [localhost on port 8780](http://127.0.0.1:8780/). The terminal prints the initial owner login generated on this installation. Keep it private. No cloud account, external API key or sample password is required.

With PowerShell, or without a POSIX shell, use these commands instead.

```sh
docker compose up -d --build --wait
docker compose exec -T web python docker/access.py
```

Two fictional stores are created on first launch. Change stores with **切换门店**. Use `docker compose stop` to stop and `docker compose start` to resume. Named volumes retain your data and initial passwords. See [operations](docs/operations.md) for an empty ledger, password changes and backup recovery.

## Try a sale

1. **算砖 · Estimate.** Enter 35 m², 5% waste, 800 × 800 mm tiles and four pieces per box. You need 58 pieces, or 15 whole boxes covering 38.4 m². The estimate does not reserve stock.
2. **商品 · Check stock.** Review available pieces, warehouse, batch and shade before committing to the order.
3. **订单 · Sell.** Add a customer and enter the pieces supplied. A sale of 60 pieces at ¥90 per m² comes to ¥3,456 before delivery and discounts. Print a customer copy without internal costs.
4. **送货 · Deliver.** Record dispatch, sign-off, returns and adjustments. Signed sales and cash received appear separately in **报表**.

| Tile calculator | Phone dashboard |
| --- | --- |
| ![Area to loose pieces and full boxes](docs/images/estimate.png) | <img src="docs/images/mobile.png" alt="Mobile store view" width="230"> |

## What's inside

- Purchasing, stock receipts, batch and shade tracking, reservations and returns
- Deposits, payments, refunds, supplier balances, expenses and payroll allocation
- Owner, finance, sales, warehouse and driver roles with store-scoped access
- Transactional posting, repeat-submission checks, audit records and period locks

Python 3.12, Django 5.2 and PostgreSQL power the app. It uses server-rendered HTML, local CSS and JavaScript. No analytics, third-party fonts or remote images are loaded by the browser.

This is a local deployment for evaluation. Review the ledger rules, tax requirements, passwords, backups, access control and HTTPS before handling real records. The default setup listens only on the host computer.

## Development

[Run the PostgreSQL test suite](docs/operations.md#tests) · [Third-party licenses](THIRD_PARTY.md) · [Security and privacy](SECURITY.md)

The application, original CSS artwork, documentation and screenshots are released under the [MIT license](LICENSE). All records in the screenshots are generated examples.
