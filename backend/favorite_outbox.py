"""Durable favorite-sale outbox; explicit SQLite path/connection. No network/import-time effects."""
from __future__ import annotations
import sqlite3, time, math, uuid, os
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

SALE_TYPES = ("red", "yellow")
FRESH_SECONDS = 45*60  # backend/main.py red/yellow visibility threshold
def push_enabled():
    return os.environ.get('SALEAPP_FAVORITE_PUSH_ENABLED') == '1'

def _enabled(override):
    return push_enabled() if override is None else override is True
CLAIM_SECONDS = 120
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS favorite_push_gates (
      recipient_id INTEGER PRIMARY KEY, verified INTEGER NOT NULL, enabled INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS favorite_push_subscriptions (
      recipient_id INTEGER NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
      PRIMARY KEY(recipient_id,kind,key))""",
    """CREATE TABLE IF NOT EXISTS favorite_sale_episodes (
      episode TEXT PRIMARY KEY, run_id TEXT NOT NULL, sale_type TEXT NOT NULL, product_id TEXT NOT NULL,
      name TEXT NOT NULL, old_price TEXT NOT NULL, new_price TEXT NOT NULL,
      place TEXT NOT NULL, group_name TEXT NOT NULL, subgroup TEXT NOT NULL,
      observed_at REAL NOT NULL, active INTEGER NOT NULL)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS favorite_sale_active
      ON favorite_sale_episodes(sale_type,product_id) WHERE active=1""",
    """CREATE TABLE IF NOT EXISTS favorite_sale_outbox (
      recipient_id INTEGER NOT NULL, episode TEXT NOT NULL, state TEXT NOT NULL,
      created_ns INTEGER NOT NULL, due_at REAL NOT NULL, claim_id TEXT,
      claimed_at REAL, attempts INTEGER NOT NULL DEFAULT 0, receipt TEXT,
      PRIMARY KEY(recipient_id,episode))""",
    "CREATE INDEX IF NOT EXISTS favorite_outbox_due ON favorite_sale_outbox(state,due_at)",
)
@contextmanager
def transaction(db_path):
    conn = sqlite3.connect(db_path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_schema(db_path):
    with transaction(db_path) as conn:
        for sql in SCHEMA:
            conn.execute(sql)

def _recipient(value):
    return type(value) is int and 0 < value <= 2**63-1

def set_recipient_gate(conn, recipient_id, *, verified=False, enabled=False):
    if not _recipient(recipient_id):
        return
    on = verified is True and enabled is True
    conn.execute("INSERT INTO favorite_push_gates VALUES(?,?,?) ON CONFLICT(recipient_id) DO UPDATE SET verified=excluded.verified,enabled=excluded.enabled",(recipient_id,int(verified is True),int(on)))
    if not on:
        conn.execute("UPDATE favorite_sale_outbox SET state='cancelled' WHERE recipient_id=? AND state IN ('pending','superseded')",(recipient_id,))
        conn.execute("DELETE FROM favorite_push_subscriptions WHERE recipient_id=?",(recipient_id,))

def remove_favorite_subscription(conn, recipient_id, kind, key):
    conn.execute("DELETE FROM favorite_push_subscriptions WHERE recipient_id=? AND kind=? AND key=?",(recipient_id,kind,key))
    for e in _rows(conn,"SELECT e.* FROM favorite_sale_outbox o JOIN favorite_sale_episodes e USING(episode) WHERE o.recipient_id=? AND o.state='superseded'",(recipient_id,)):
        if not _match(conn,recipient_id,e):
            conn.execute("UPDATE favorite_sale_outbox SET state='cancelled' WHERE recipient_id=? AND episode=? AND state='superseded'",(recipient_id,e["episode"]))
def _norm(value):
    return " ".join(str(value or "").replace("\xa0"," ").split())

def _amount(value):
    if isinstance(value,bool):
        return None
    try:
        v=Decimal(str(value))
        return v if v.is_finite() and 0<v<=Decimal("10000000") and v==v.quantize(Decimal(".01")) else None
    except (InvalidOperation,ValueError,TypeError):
        return None

def _product(raw,sale_type):
    if not isinstance(raw,dict) or raw.get("type",sale_type)!=sale_type:
        return None
    ident=raw.get("id")
    if not isinstance(ident,(str,int)) or isinstance(ident,bool):
        return None
    ident=str(ident).strip()
    name=_norm(raw.get("name"))
    old,new=_amount(raw.get("oldPrice")),_amount(raw.get("currentPrice"))
    if not ident or len(ident)>160 or not name or len(name)>500 or old is None or new is None or new>=old:
        return None
    stock=raw.get("stock")
    if stock is not None:
        try:
            if not math.isfinite(float(stock)) or float(stock)<=0: return None
        except (TypeError,ValueError): return None
    group=_norm(raw.get("group") or raw.get("category"))[:200]
    subgroup=_norm(raw.get("subgroup"))[:200]
    place="ВкусВилл · "+("красная" if sale_type=="red" else "жёлтая")+" скидка"
    if group: place+=" · "+group
    if subgroup: place+=" / "+subgroup
    return ident,name,format(old,'.2f'),format(new,'.2f'),place+"; адрес магазина не подтверждён",group,subgroup
def _authorized(conn, recipient):
    return bool(conn.execute("SELECT 1 FROM favorite_push_gates WHERE recipient_id=? AND verified=1 AND enabled=1",(recipient,)).fetchone())

def _match(conn, recipient, episode):
    # Verified provenance AND active actual favorite membership.
    pid,group,sub=episode["product_id"],episode["group_name"],episode["subgroup"]
    if conn.execute("""SELECT 1 FROM favorite_push_subscriptions s JOIN favorite_products f
       ON f.user_id=s.recipient_id AND f.product_id=s.key WHERE s.recipient_id=? AND s.kind='product' AND s.key=?""",(recipient,pid)).fetchone(): return True
    rows=conn.execute("""SELECT s.key FROM favorite_push_subscriptions s JOIN favorite_categories f
       ON f.user_id=s.recipient_id AND f.category_key=s.key WHERE s.recipient_id=? AND s.kind='category'""",(recipient,))
    for (key,) in rows:
        if group and key.startswith("group:") and _norm(key[6:])==group: return True
        if group and sub and key.startswith("subgroup:") and "/" in key[9:]:
            g,s=key[9:].split("/",1)
            if _norm(g)==group and _norm(s)==sub: return True
    return False

def _fresh(episode, now):
    return episode["active"]==1 and 0<=now-episode["observed_at"]<=FRESH_SECONDS

def _superseded(conn, e, now):
    if e["active"]!=0:return False
    return bool(conn.execute("SELECT 1 FROM favorite_sale_episodes WHERE run_id=? AND active=1 AND observed_at BETWEEN ? AND ?",(e["run_id"],now-FRESH_SECONDS,now)).fetchone())

def _enqueue(conn, recipient, episode, t_ns, now, *, revive=False):
    if not _authorized(conn,recipient) or not _fresh(episode,now) or not _match(conn,recipient,episode): return 0
    n=conn.execute("""UPDATE favorite_sale_outbox SET state='pending', attempts=0, created_ns=?,due_at=?,receipt=NULL,claim_id=NULL,claimed_at=NULL WHERE recipient_id=? AND episode=? AND (state='superseded' OR (state='cancelled' AND ?))""",(t_ns,now,recipient,episode['episode'],int(revive))).rowcount
    if n:return n
    return conn.execute("""INSERT OR IGNORE INTO favorite_sale_outbox
      (recipient_id,episode,state,created_ns,due_at) VALUES(?,?,'pending',?,?)""",(recipient,episode["episode"],t_ns,now)).rowcount

def _rows(conn, query, args=()):
    cur=conn.execute(query,args)
    return [dict(zip([x[0] for x in cur.description],tuple(row))) for row in cur.fetchall()]
def enqueue_for_favorite(conn, *, recipient_id, kind, key, observed_at_ns, authorization=False, enabled=False):
    if not (_recipient(recipient_id) and authorization is True and enabled is True and kind in ("product","category") and isinstance(key,str) and key): return 0
    set_recipient_gate(conn,recipient_id,verified=True,enabled=True)
    conn.execute("INSERT OR IGNORE INTO favorite_push_subscriptions VALUES(?,?,?)",(recipient_id,kind,key))
    now=time.time()
    episodes=_rows(conn,"SELECT * FROM favorite_sale_episodes WHERE active=1")
    def matches_new(e):
        if kind=='product': return e['product_id']==key
        if key.startswith('group:'): return bool(e['group_name']) and _norm(key[6:])==e['group_name']
        if key.startswith('subgroup:') and '/' in key[9:]:
            g,sub=key[9:].split('/',1)
            return bool(e['group_name'] and e['subgroup']) and (_norm(g),_norm(sub))==(e['group_name'],e['subgroup'])
        return False
    return sum(_enqueue(conn,recipient_id,e,observed_at_ns,now,revive=True) for e in episodes if matches_new(e))

def observe_in_transaction(conn, products, sale_type, observed_monotonic_ns, *, complete=False, observed_at=None, enabled=None):
    if sale_type not in SALE_TYPES or not isinstance(products,list): raise ValueError("Unsupported observation")
    now=time.time()
    stamp=now if observed_at is None else observed_at
    if not isinstance(stamp,(float,int)) or isinstance(stamp,bool) or not math.isfinite(stamp) or not 0<=now-stamp<=FRESH_SECONDS: return {"episodes":[],"enqueued":0}
    entries=[_product(raw,sale_type) for raw in products]
    keyed={}; conflicts=set()
    coherent=all(e is not None for e in entries)
    for e in entries:
        if e is not None:
            if e[0] in keyed and keyed[e[0]]!=e: coherent=False; conflicts.add(e[0])
            else: keyed[e[0]]=e
    for conflict in conflicts: keyed.pop(conflict,None)
    if not coherent: complete=False
    if complete:
        for old in _rows(conn,"SELECT episode,run_id,product_id,observed_at FROM favorite_sale_episodes WHERE active=1 AND sale_type=?",(sale_type,)):
            if old["product_id"] not in keyed and old["observed_at"]<=stamp:
                conn.execute("UPDATE favorite_sale_episodes SET active=0,observed_at=? WHERE episode=?",(stamp,old["episode"]))
                conn.execute("UPDATE favorite_sale_outbox SET state='cancelled' WHERE state='superseded' AND episode IN (SELECT episode FROM favorite_sale_episodes WHERE run_id=?)",(old["run_id"],))
    ids=[]; count=0
    if not _enabled(enabled):
        conn.execute("UPDATE favorite_sale_outbox SET state='cancelled' WHERE state IN ('pending','superseded')")
        conn.execute("UPDATE favorite_sale_outbox SET state='unknown' WHERE state='inflight'")
    recipients=[r[0] for r in conn.execute("SELECT recipient_id FROM favorite_push_gates WHERE verified=1 AND enabled=1")] if _enabled(enabled) else []
    for pid,e in keyed.items():
        previous=_rows(conn,"SELECT * FROM favorite_sale_episodes WHERE active=1 AND sale_type=? AND product_id=?",(sale_type,pid))
        if previous and previous[0]['observed_at']>stamp: continue
        if not previous and conn.execute('SELECT 1 FROM favorite_sale_episodes WHERE active=0 AND sale_type=? AND product_id=? AND observed_at>=?',(sale_type,pid,stamp)).fetchone(): continue
        if previous:
            active=previous[0]; run_id=active['run_id']
            same=(active['old_price'],active['new_price'])==(e[2],e[3])
            if not same and active['observed_at']>=stamp:continue
            if same: episode=active['episode']
            else:
                conn.execute("UPDATE favorite_sale_episodes SET active=0,observed_at=? WHERE episode=?",(stamp,active['episode']))
                seen=_rows(conn,"SELECT episode FROM favorite_sale_episodes WHERE run_id=? AND old_price=? AND new_price=?",(run_id,e[2],e[3]))
                episode=seen[0]['episode'] if seen else None
        else:run_id=uuid.uuid4().hex;episode=None
        if episode:
            conn.execute("""UPDATE favorite_sale_episodes SET name=?,old_price=?,new_price=?,place=?,group_name=?,subgroup=?,observed_at=?,active=1 WHERE episode=?""",(*e[1:],stamp,episode))
        else:
            episode=uuid.uuid4().hex
            conn.execute("INSERT INTO favorite_sale_episodes VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",(episode,run_id,sale_type,*e,stamp))
        ids.append(episode)
        row=_rows(conn,"SELECT * FROM favorite_sale_episodes WHERE episode=?",(episode,))[0]
        count+=sum(_enqueue(conn,r,row,observed_monotonic_ns,now) for r in recipients)
    return {"episodes":ids,"enqueued":count}

def observe_scrape_batch(db_path, products, sale_type, observed_monotonic_ns, *, complete=False, observed_at=None, enabled=None):
    with transaction(db_path) as conn:
        return observe_in_transaction(conn,products,sale_type,observed_monotonic_ns,complete=complete,observed_at=observed_at,enabled=enabled)

@dataclass(frozen=True)
class Ack:
    receipt: str

class DefiniteFailure(Exception):
    def __init__(self,retry_after=1):
        super().__init__("Definite rejection")
        self.retry_after=retry_after

def _message(e):
    return f"{e['name']}\nСтарая цена: {e['old_price']} ₽\nНовая цена: {e['new_price']} ₽\nГде: {e['place']}"
def _gate(gate,recipient):
    try: return gate(recipient) is True
    except Exception: return False

def pause_pending(db_path):
    with transaction(db_path) as conn:
        pending=conn.execute("UPDATE favorite_sale_outbox SET state='cancelled' WHERE state IN ('pending','superseded')").rowcount
        conn.execute("UPDATE favorite_sale_outbox SET state='unknown' WHERE state='inflight'")
        return pending

def _claim(db_path, now):
    with transaction(db_path) as conn:
        conn.execute("UPDATE favorite_sale_outbox SET state='unknown' WHERE state='inflight' AND claimed_at<=?",(now-CLAIM_SECONDS,))
        while True:
            pending=_rows(conn,"""SELECT o.*,e.* FROM favorite_sale_outbox o JOIN favorite_sale_episodes e USING(episode)
               WHERE o.state='pending' AND o.due_at<=? ORDER BY o.due_at,o.created_ns LIMIT 50""",(now,))
            if not pending:return None
            for e in pending:
                recipient=e['recipient_id']
                eligible=_authorized(conn,recipient) and _match(conn,recipient,e)
                if not eligible or not _fresh(e,now):
                    state='superseded' if eligible and _superseded(conn,e,now) else 'cancelled'
                    conn.execute("UPDATE favorite_sale_outbox SET state=? WHERE recipient_id=? AND episode=?",(state,recipient,e['episode']));continue
                claim=uuid.uuid4().hex
                conn.execute("""UPDATE favorite_sale_outbox SET state='inflight',claim_id=?,claimed_at=?,attempts=attempts+1
                  WHERE recipient_id=? AND episode=? AND state='pending'""",(claim,now,recipient,e['episode']))
                return e,claim

def dispatch_one(db_path, send, *, gate=lambda _:False, now=None, enabled=None):
    """One claim; send(recipient_id, plain_text, event_key) must return Ack.
    Known rejects may retry; ambiguous/disconnected outcomes are terminal unknown.
    """
    clock=time.time() if now is None else now
    if not _enabled(enabled):
        pause_pending(db_path)
        return 'idle'
    item=_claim(db_path,clock)
    if item is None: return "idle"
    e,claim=item
    recipient=e["recipient_id"]; episode=e["episode"]
    # Runtime gate outside transaction, then recheck all persisted state including lease ownership.
    permit=_enabled(enabled) and _gate(gate,recipient)
    checked=time.time() if now is None else clock
    with transaction(db_path) as conn:
        latest=_rows(conn,"SELECT * FROM favorite_sale_episodes WHERE episode=?",(episode,))[0]
        owns=conn.execute("SELECT 1 FROM favorite_sale_outbox WHERE recipient_id=? AND episode=? AND claim_id=? AND state='inflight' AND claimed_at>?",(recipient,episode,claim,checked-CLAIM_SECONDS)).fetchone()
        if not owns:return "unknown"
        eligible=permit and _authorized(conn,recipient) and _match(conn,recipient,latest)
        allowed=eligible and _fresh(latest,checked)
        superseded=eligible and not allowed and _superseded(conn,latest,checked)
    state="superseded" if superseded and _enabled(enabled) else "cancelled"; receipt=None; due=clock
    if allowed and _enabled(enabled):
        try:
            accepted=send(recipient,_message(latest),f"{recipient}:{episode}")
            if isinstance(accepted,Ack) and isinstance(accepted.receipt,str) and accepted.receipt.strip():
                state="sent"; receipt=accepted.receipt[:200]
            else: state="unknown"
        except DefiniteFailure as reject:
            delay=reject.retry_after
            if not isinstance(delay,(int,float)) or isinstance(delay,bool) or not math.isfinite(delay) or delay<0:
                state="unknown"
            elif e["attempts"]+1>=5: state="failed"
            else: state="pending"; due=(time.time() if now is None else clock)+max(0.2,delay)
        except Exception:
            state="unknown"
    retry_permit=_enabled(enabled) and _gate(gate,recipient) if state=="pending" else False
    with transaction(db_path) as conn:
        if state=="pending" and (not _authorized(conn,recipient) or not _match(conn,recipient,latest) or not retry_permit):
            state="cancelled"
        if state=="superseded":
            current=_rows(conn,"SELECT * FROM favorite_sale_episodes WHERE episode=?",(episode,))[0]
            if not _enabled(enabled) or not _authorized(conn,recipient) or not _match(conn,recipient,current):state="cancelled"
            elif _fresh(current,time.time() if now is None else clock):state="pending";due=time.time() if now is None else clock
        updated=conn.execute("""UPDATE favorite_sale_outbox SET state=?,receipt=?,due_at=?,claim_id=NULL,claimed_at=NULL
          WHERE recipient_id=? AND episode=? AND claim_id=? AND state='inflight'""",(state,receipt,due,recipient,episode,claim)).rowcount
        if updated!=1:return 'unknown'
    return state
