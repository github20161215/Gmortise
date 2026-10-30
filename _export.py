"""从本地 MySQL 导出部署用初始化 SQL（表结构 + 数据，不含 accounts）。

用法：python _export.py  -> 输出 ../deploy/ttguoguo/init/01-data.sql
"""
import json
import os
import pymysql
from pymysql.converters import escape_item

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "token-svc", "db_config.json")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deploy", "ttguoguo", "init", "01-data.sql")
# accounts 故意不导出：服务器由 ADMIN_USER / ADMIN_PASS 环境变量新建强口令管理员
TABLES = ["tokens", "token_grants", "tools", "prompts", "kb_entries", "assets"]

conf = json.load(open(SRC, encoding="utf-8"))
conn = pymysql.connect(host=conf["host"], port=conf["port"], user=conf["user"],
                       password=conf["password"], database=conf["database"],
                       charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)
cur = conn.cursor()

lines = ["-- 由 _export.py 从本地库导出，用于 /ttguoguo 首次初始化",
         "SET NAMES utf8mb4;", "SET FOREIGN_KEY_CHECKS=0;", ""]
counts = {}
for t in TABLES:
    cur.execute(f"SHOW CREATE TABLE `{t}`")
    ddl = cur.fetchone()["Create Table"]
    ddl = ddl.replace("CREATE TABLE `", "CREATE TABLE IF NOT EXISTS `", 1)
    lines.append(f"-- ---------- {t} ----------")
    lines.append(ddl + ";")

    cur.execute(f"SELECT * FROM `{t}`")
    rows = cur.fetchall()
    counts[t] = len(rows)
    if rows:
        cols = list(rows[0].keys())
        collist = ", ".join(f"`{c}`" for c in cols)
        for r in rows:
            vals = ", ".join(
                escape_item(r[c], "utf8mb4") if r[c] is not None else "NULL" for c in cols
            )
            lines.append(f"INSERT IGNORE INTO `{t}` ({collist}) VALUES ({vals});")
    lines.append("")

lines.append("SET FOREIGN_KEY_CHECKS=1;")
os.makedirs(os.path.dirname(OUT), exist_ok=True)
with open(OUT, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")
print("written", OUT, os.path.getsize(OUT), "bytes; rows:", counts)
conn.close()
