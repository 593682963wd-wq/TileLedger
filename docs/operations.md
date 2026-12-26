# Operations · 安装与备份

[English](../README.md) · [简体中文](../README.zh-CN.md)

## First launch · 首次启动

Use the Docker Compose plugin with support for `up --wait`. From the repository root, run `./start.sh`. It builds the application, creates installation-specific secrets, waits for PostgreSQL, applies migrations and creates two sample stores. Open [the local site](http://127.0.0.1:8780/). Only the web port is published, bound to IPv4 loopback. The first build needs access to the upstream container images and Python packages.

首次运行需要下载基础镜像和依赖。默认演示版会生成两个模拟门店，店主可切店。店员按销售、仓库、司机和财务分配角色。初始密码随机生成，重复启动不会重置密码。请在可信的本机终端查看，避免在录屏、直播或共享日志中运行显示密码的命令。

| Task / 操作 | Command |
| --- | --- |
| Check containers / 查看状态 | `docker compose ps` |
| Read initial owner login / 读取初始账号 | `docker compose exec -T web python docker/access.py` |
| Change the demo password / 修改演示店主密码 | `docker compose exec web python manage.py changepassword demo-owner` |
| Stop / 暂停 | `docker compose stop` |
| Resume / 恢复 | `docker compose start` |
| Rebuild after a source update / 升级前先备份 | `docker compose up -d --build --wait` |

The access volume contains initial credentials. Changing a password invalidates the old one, but the initial file stays unchanged. Keep Docker and backup access restricted. Do not use `down -v` on a ledger you want to keep.

初始密码保存在独立的 access 数据卷内。改密后原文件中的旧密码失效。数据库卷、密钥卷和账号卷应配套保管。卸载或清空数据卷会导致数据丢失。

## Empty ledger · 空白账本

Use a different Compose project and web port for an empty store. Keep these settings in the current shell for all subsequent commands, including backups. Open the [empty store](http://127.0.0.1:8781/) in a separate browser profile to keep sessions apart.

在单独的终端里指定新的项目名和端口，使用全新的数据卷创建一家无订单、无客户的门店。后续操作都在这个终端中执行。不同端口的浏览器可能共享登录状态，建议用独立的浏览器配置文件操作。

```sh
export COMPOSE_PROJECT_NAME=tileledger-blank LEDGER_MODE=blank TILELEDGER_PORT=8781
./start.sh
docker compose exec web python manage.py changepassword owner
```

New stores start with posting disabled. Verify opening balances, stock units, purchase costs, delivery confirmation and payroll rules before explicitly enabling entries. Start with a test ledger. The command below enables posting for this empty installation only.

新门店默认不能记账。先核对期初余额、库存单位、采购成本、签收和工资规则。确认本次安装适用后，才在空白版的终端执行下列命令。启用后，可从首页添加商品、客户、供应商和收款账户。

```sh
docker compose exec web python manage.py bootstrap --confirm-rules
```

## Backup and restore · 备份与恢复

Run `./backup.sh` in a POSIX shell. The script checks the archive directory in a PostgreSQL custom dump. Protect the resulting file in `.backups/` as private data. The database contains password hashes, but the dump does not include the installation keys or initial password files. Keep independent protected copies of those volumes.

使用 `./backup.sh` 生成数据库备份并检查归档目录。备份含业务记录和密码摘要，请加密另存。密钥和初始密码文件需单独保管。建议定期在独立库演练恢复，核对订单、库存和收款。

To rehearse a restore without touching the active database, set `DUMP` to the file just created. Choose a fresh database name each time. The first command must succeed before the restore starts.

下面用新库演练恢复。把 DUMP 换成实际备份路径。每次选择未使用过的库名，创建失败时不要继续，不要覆盖原库。

```sh
DUMP=".backups/ledger-<timestamp>.dump"
docker compose exec -T db createdb -U ledger restore_check &&
docker compose exec -T db pg_restore --exit-on-error --no-owner --no-acl -U ledger -d restore_check < "$DUMP" &&
docker compose exec -T db psql -U ledger -d restore_check -c 'SELECT count(*) FROM sales_salesorder'
```

## Tests

Use Python 3.12 and an isolated PostgreSQL database. Supply `DATABASE_URL` through your local secret manager. The test role needs permission to create a separate database. Never point tests at a live store.

测试使用可创建独立测试库的 PostgreSQL 账号。仅在隔离环境下设置 `DATABASE_URL`，不要复用真实门店的连接。项目不会读取上级目录中的配置文件。

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.txt
export APP_ENV=demo LEDGER_MODE=demo TEST_DATABASE_NAME=test_tileledger
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(64))')"
python manage.py check
python manage.py collectstatic --noinput
python manage.py makemigrations --check --dry-run
python -m pytest -q
```
