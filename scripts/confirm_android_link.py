"""Operator-only: bind two proven identities; never move grants, media or balances."""
import hashlib
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sqlite3


def confirm(test, live, now):
    since = (now-timedelta(minutes=10)).isoformat()
    messages = live.execute("""SELECT f.message,f.created_at,u.id FROM service_feedback f JOIN users u ON u.id=f.user_id
         WHERE u.platform='max' AND f.created_at>=? AND f.created_at<=?
         AND f.message GLOB 'RAVUNA-LINK-*'""", (since, now.isoformat())).fetchall()
    changed = 0
    with test:
        for actor, stamp, issued in test.execute("""SELECT actor,challenge,issued FROM android_pair
                WHERE max_hash IS NULL AND issued>=? AND issued<=?""",(since, now.isoformat())).fetchall():
            owners = {uid for message,at,uid in messages if at>=issued and
                      hashlib.sha256(message.encode()).hexdigest()==stamp}
            if len(owners)!=1:
                continue
            key = hashlib.sha256(("max:"+owners.pop()).encode()).hexdigest()
            changed += test.execute("""UPDATE OR IGNORE android_pair SET max_hash=?,challenge=NULL
                WHERE actor=? AND challenge=? AND max_hash IS NULL""",(key,actor,stamp)).rowcount
    return changed


if __name__ == "__main__":
    data = Path("/opt/photo-bot/data")
    with sqlite3.connect((data/"photo_bot.sqlite3").as_uri()+"?mode=ro",uri=True) as db:
        with sqlite3.connect((data/"android-closed/data/photo_bot.sqlite3").as_uri()+"?mode=rw",uri=True) as mobile:
            print("confirmed:",confirm(mobile,db,datetime.now(timezone.utc)))
