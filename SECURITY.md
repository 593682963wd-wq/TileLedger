# Security and privacy · 安全与隐私

TileLedger is designed for self-hosted evaluation on a trusted computer. The
default Compose configuration publishes the application on loopback and keeps
PostgreSQL off host ports. Do not expose it through a tunnel or port forward.
For any network deployment, use a production configuration with HTTPS, strict
host and origin checks, restricted database privileges, tested backups and a
review of store permissions. Leave automatic login disabled.

演示账本仅供练习。请勿上传真实客户、商品进价、银行流水、个人证件或门店资料。
默认配置限本机使用。对外服务前应另行配置 HTTPS、域名和来源限制，核对数据库
权限、备份恢复、门店规则和人员授权。

Keep initial access files, database dumps, logs and screenshots of real orders
out of version control. If you discover a problem, use GitHub private
vulnerability reporting when available. Never include credentials, customer
data or private transaction details in a public issue.

如发现安全问题，优先使用仓库的私密漏洞报告功能。公开讨论只能用虚构数据，
请勿附上账号密码、客户资料、账本、内部地址或原始日志。
