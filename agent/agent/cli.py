"""Komut satırı aracı (agent konteynerinin içinde çalışır):

  docker compose exec agent python -m agent.cli status
  docker compose exec agent python -m agent.cli approvals
  docker compose exec agent python -m agent.cli audit --limit 30
  docker compose exec agent python -m agent.cli verify-audit
  docker compose exec agent python -m agent.cli shadow-report
  docker compose exec agent python -m agent.cli ai-stats
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .store import Store


def _store() -> Store:
    dsn = os.environ.get("AGENT_DB_URL")
    if not dsn:
        sys.exit("AGENT_DB_URL tanımlı değil")
    return Store(dsn, wait_s=5)


def cmd_status(s: Store, _a) -> None:
    print("— İmleçler:", {r["mode"]: r["last_event_id"] for r in s.q("SELECT * FROM agent_cursor")} or "yok")
    print("— Olay sonuçları (mod / karar / adet):")
    for r in s.q("SELECT mode, verdict, count(*)::int AS n FROM event_log GROUP BY 1,2 ORDER BY 1,2"):
        print(f"   {r['mode']:<7} {r['verdict'] or '(karar yok)':<10} {r['n']}")
    print("— Sipariş durumları:", {r["status"]: r["n"] for r in s.q("SELECT status, count(*)::int AS n FROM order_state GROUP BY 1")} or "yok")
    pend = s.approvals("pending")
    print(f"— Bekleyen onay/alarm: {len(pend)}")
    for r in s.q("SELECT kind, count(*)::int AS n FROM approvals WHERE status='pending' GROUP BY 1 ORDER BY 1"):
        print(f"   {r['kind']:<22} {r['n']}")
    ok, n, msg = s.verify_audit()
    print(f"— Denetim kaydı: {n} satır, {msg}")


def cmd_approvals(s: Store, a) -> None:
    rows = s.approvals(None if a.all else "pending")
    if not rows:
        print("Bekleyen kayıt yok.")
        return
    for r in rows:
        print(f"#{r['id']:<4} [{r['status']}] {r['kind']:<20} {r['created_at']:%Y-%m-%d %H:%M:%S}  {r['summary']}")
        if a.details:
            print("      ", json.dumps(r["details"], ensure_ascii=False))
    print("\n(Onaylamak/reddetmek için panoyu kullan: http://localhost:3005)")


def cmd_audit(s: Store, a) -> None:
    if a.event:
        rows = s.q("SELECT * FROM audit_log WHERE event_id=%s ORDER BY id", (a.event,))
    else:
        rows = list(reversed(s.q("SELECT * FROM audit_log ORDER BY id DESC LIMIT %s", (a.limit,))))
    for r in rows:
        ev = f"olay {r['event_id']}" if r["event_id"] else "-"
        print(f"{r['ts']:%H:%M:%S} {r['mode']:<6} {ev:<10} {r['kind']:<20} {r['message']}")


def cmd_verify(s: Store, _a) -> None:
    ok, n, msg = s.verify_audit()
    print(f"{'✔' if ok else '✘'} {n} satır kontrol edildi: {msg}")
    sys.exit(0 if ok else 1)


def cmd_shadow_report(s: Store, _a) -> None:
    rows = s.q("SELECT type, verdict, count(*)::int AS n FROM event_log WHERE mode='shadow' GROUP BY 1,2 ORDER BY 1,2")
    if not rows:
        print("Gölge modunda kayıtlı olay yok.")
        return
    print(f"{'olay türü':<28} {'karar':<10} adet")
    for r in rows:
        print(f"{r['type']:<28} {r['verdict'] or '-':<10} {r['n']}")


def cmd_ai_stats(s: Store, _a) -> None:
    """Yapay zekâ notlarının ölçümü: kaçı doğrulamadan geçti, öneri insan kararıyla ne kadar uyuştu."""
    rows = s.q("SELECT details->'ai'->>'status' AS st, count(*)::int AS n, avg((details->'ai'->>'ms')::int)::int AS ms "
               "FROM approvals WHERE details ? 'ai' GROUP BY 1 ORDER BY 1")
    if not rows:
        print("Henüz yapay zekâ notu yok (LLM_ENABLED=true ve Ollama açık mı?).")
        return
    total = sum(r["n"] for r in rows)
    print(f"Toplam not: {total}")
    for r in rows:
        print(f"   {r['st']:<10} {r['n']:>5}  (ort. süre {r['ms'] or 0} ms)")
    why = s.q("SELECT details->'ai'->>'why' AS why, count(*)::int AS n FROM approvals WHERE details->'ai'->>'status'='rejected' GROUP BY 1 ORDER BY 2 DESC")
    if why:
        print("— Doğrulamadan geçemeyenlerin nedenleri:")
        for r in why:
            print(f"   {r['why']:<40} {r['n']}")
    rec = s.q("SELECT details->'ai'->>'recommendation' AS rec, decision, count(*)::int AS n FROM approvals "
              "WHERE details->'ai'->>'status'='ok' AND details->'ai'->>'recommendation' IS NOT NULL GROUP BY 1,2 ORDER BY 1,2")
    if rec:
        print("— Öneri / insanın verdiği karar:")
        for r in rec:
            print(f"   öneri {r['rec']:<8} karar {r['decision'] or '(bekliyor)':<10} {r['n']}")
        judged = [r for r in rec if r["decision"] in ("approve", "reject") and r["rec"] in ("approve", "reject")]
        if judged:
            agree = sum(r["n"] for r in judged if r["rec"] == r["decision"])
            tot = sum(r["n"] for r in judged)
            print(f"— İnsanla uyum (onayla/reddet önerileri): {100 * agree / tot:.1f}% ({agree}/{tot})")


def main() -> None:
    p = argparse.ArgumentParser(prog="agent.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    ap = sub.add_parser("approvals")
    ap.add_argument("--all", action="store_true", help="çözülmüş olanları da göster")
    ap.add_argument("--details", action="store_true", help="ayrıntıları da yaz")
    ap.set_defaults(fn=cmd_approvals)
    au = sub.add_parser("audit")
    au.add_argument("--limit", type=int, default=30)
    au.add_argument("--event", type=int, help="tek bir olayın kayıtları")
    au.set_defaults(fn=cmd_audit)
    sub.add_parser("verify-audit").set_defaults(fn=cmd_verify)
    sub.add_parser("ai-stats").set_defaults(fn=cmd_ai_stats)
    sub.add_parser("shadow-report").set_defaults(fn=cmd_shadow_report)
    a = p.parse_args()
    a.fn(_store(), a)


if __name__ == "__main__":
    main()
