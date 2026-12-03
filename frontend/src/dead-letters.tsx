import { useState } from "react";
import { api } from "./api";

export type DeadLetter = {
  id: string;
  original_job_id: string;
  disposition: string;
  disposition_note?: string | null;
  replay_run_id?: string | null;
};

const ACTIONS = [
  ["handled", "已处理"], ["discarded", "放弃"], ["review", "人工核查"], ["replayed", "创建新任务重放"],
] as const;

export function DeadLetterActions({ jobs, userId, onChange }: {
  jobs: DeadLetter[];
  userId: string;
  onChange: () => void;
}) {
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function dispose(job: DeadLetter, action: string) {
    if (!note.trim() || busy) return;
    setBusy(true); setError("");
    try {
      await api(`/api/dead-letters/${encodeURIComponent(job.id)}/dispose`, {
        method: "POST", headers: { "Content-Type": "application/json", "X-User-Id": userId },
        body: JSON.stringify({ action, note: note.trim() }),
      });
      setNote(""); onChange();
    } catch (err) { setError(err instanceof Error ? err.message : "处置失败"); }
    finally { setBusy(false); }
  }
  if (!jobs.length) return null;
  return <section className="card">
    <h3>死信处置</h3>
    <p className="muted">重放会创建新任务并保留原记录；已认领的副作用复用原业务记录，无法确认时转人工核查。</p>
    <label>处置原因 <input value={note} maxLength={1000} onChange={(event) => setNote(event.target.value)} /></label>
    {error && <p className="error">{error}</p>}
    {jobs.map((job) => <div key={job.id}>
      <p>{job.disposition} · {job.disposition_note || "待处置"}
        {job.replay_run_id && <> · <a href={`?run_id=${encodeURIComponent(job.replay_run_id)}`}>查看重放任务</a></>}
      </p>
      {["pending", "review"].includes(job.disposition) && ACTIONS.map(([action, label]) =>
        <button key={action} type="button" className="btn" disabled={busy || !note.trim()}
          onClick={() => void dispose(job, action)}>{label}</button>)}
    </div>)}
  </section>;
}
