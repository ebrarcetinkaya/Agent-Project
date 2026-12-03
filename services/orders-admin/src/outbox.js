// Outbox olayı yazar. "db" parametresi pool ya da bir transaction client'ı olabilir.
export async function emit(db, { type, aggregateId = null, actor, payload = {}, processed = false }) {
  const a = actor ?? { type: 'anonymous' };
  await db.query(
    `INSERT INTO outbox (type, aggregate_id, actor_type, actor_id, actor_role, payload, status, processed_at)
     VALUES ($1, $2, $3, $4, $5, $6, $7, CASE WHEN $8 THEN now() END)`,
    [
      type,
      aggregateId === null ? null : String(aggregateId),
      a.type,
      a.id ?? null,
      a.role ?? null,
      JSON.stringify(payload),
      processed ? 'processed' : 'pending',
      processed,
    ],
  );
}
