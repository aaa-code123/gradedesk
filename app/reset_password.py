"""忘記密碼時，由管理主機的人重設：python -m app.reset_password 帳號

不給帳號就列出所有帳號。新密碼用 getpass 輸入，畫面不顯示，也不會留在指令紀錄裡。
重設後這個帳號在所有裝置上的登入都會被登出。資料位置和網站相同（GRADING_DATA_DIR，預設 instance/）。
Docker：sudo docker exec -it gradedesk python -m app.reset_password 帳號
"""

import getpass
import sys

from app import config
from app.db import Database
from app.services import auth


def main(argv: list[str] | None = None, ask=getpass.getpass) -> int:
    argv = sys.argv[1:] if argv is None else argv
    path = config.DATA_DIR / config.DATABASE_NAME
    if not path.exists():
        print(f"找不到資料庫：{path}（請確認 GRADING_DATA_DIR）")
        return 1
    db = Database(path)
    if not argv:
        with db.connect() as conn:
            names = [row["username"] for row in conn.execute("SELECT username FROM users ORDER BY id")]
        print("用法：python -m app.reset_password 帳號")
        print("目前的帳號：" + ("、".join(names) if names else "（沒有）"))
        return 1
    username = argv[0]
    password = ask(f"{username} 的新密碼（至少 {auth.MIN_PASSWORD_LENGTH} 個字元，畫面不會顯示）：")
    if password != ask("再輸入一次："):
        print("兩次輸入的密碼不一樣，沒有修改。")
        return 1
    try:
        auth.reset_password(db, username, password)
    except auth.AuthError as error:
        print(f"{error}，沒有修改。")
        return 1
    print(f"已重設 {username} 的密碼，所有裝置上的登入都已登出。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
