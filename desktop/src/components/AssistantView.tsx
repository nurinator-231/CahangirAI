import React, { useEffect, useMemo, useState } from "react";
import { Check, FileAudio, FileText, Inbox, Link2, MessageCircleQuestion, RefreshCw, Undo2, X } from "lucide-react";
import { AppConfig } from "../types";
import { api, errText } from "../services/api";
import { Language } from "../services/i18n";
import { fmtClock, fmtMinutes, fmtWhen, Planner, prefsFrom } from "../services/planner";
import { applyOps, Intel, learnedDurations, PlanData } from "../services/intelligence";

interface Props {
  lang: Language;
  config: AppConfig;
  data: PlanData;
  onChanged: () => void;
  toast: (type: "info" | "success" | "warning" | "error", text: string) => void;
}
type Tab = "ask" | "inbox" | "insights" | "import" | "google" | "history";

const L = {
  az: {
    ask: "Soruş", inbox: "Gələnlər", insights: "Təhlil", import: "İdxal", google: "Google", history: "Tarixçə",
    askPh: "Məs: Bu saat boşam? · Sabah nə vaxt boşam? · Ən vacib işim hansıdır? · Cümə günü təqdimatı bitirməliyəm, 3 saat",
    send: "Göndər", apply: "Tətbiq et", confirm: "Təsdiqlə", accept: "Qəbul et", reject: "Rədd et", replan: "Yenidən planla",
    noPending: "Təsdiq gözləyən heç nə yoxdur.", conf: "etibarlılıq", match: "uyğunluq", source: "mənbə", questions: "Sual",
    conflicts: "Ziddiyyətlər", noConflicts: "Ziddiyyət yoxdur.", priorities: "Prioritetlər", availability: "Bu günün boş vaxtı",
    learning: "Öyrənilənlər", reset: "Öyrənilənləri sıfırla", applyCal: "Planlaşdırarkən öyrənilmiş müddətləri istifadə et", quality: "Plan keyfiyyəti",
    pickTxt: "TXT faylı seç", pickAudio: "Audio (MP3) seç", stt: "Nitqin tanınması", sttOff: "əlçatmaz", imported: "namizəd Gələnlərə əlavə olundu",
    connect: "Google hesabını qoş", allowWrite: "Cahangir Google Calendar-a yaza bilsin (istəyə bağlı)", pasteHint: "Google icazə verdikdən sonra brauzer açıla bilməyən səhifəyə keçəcək — ünvan sətrindəki tam URL-i bura yapışdırın:",
    finish: "Qoşulmanı tamamla", disconnect: "Ayır", deleteImported: "İdxal olunanları da sil", syncNow: "İndi sinxron et", calendars: "Təqvimlər",
    gmail: "Gmail təhlili", log: "Jurnal", notConfigured: "Serverdə Google inteqrasiyası qurulmayıb (CAHANGIR_GOOGLE_CLIENT_ID).", connected: "Qoşulub",
    undo: "Geri al", reverted: "geri alınıb", noHistory: "Plan dəyişikliyi yoxdur.", done: "Hazırdır", needsConfirm: "Təsdiq tələb olunur",
    whyConfirm: "Səbəb", added: "əlavə olundu", pendingQ: "dəqiqləşdirmə gözləyir",
  },
  en: {
    ask: "Ask", inbox: "Inbox", insights: "Insights", import: "Import", google: "Google", history: "History",
    askPh: "e.g. Am I free now? · When am I free tomorrow? · What is my most important task? · Finish the presentation by Friday, 3 hours",
    send: "Send", apply: "Apply", confirm: "Confirm", accept: "Accept", reject: "Reject", replan: "Re-plan",
    noPending: "Nothing waiting for confirmation.", conf: "confidence", match: "match", source: "source", questions: "Question",
    conflicts: "Conflicts", noConflicts: "No conflicts.", priorities: "Priorities", availability: "Free time today",
    learning: "What Cahangir learned", reset: "Reset learning", applyCal: "Use learned durations when planning", quality: "Plan quality",
    pickTxt: "Choose TXT file", pickAudio: "Choose audio (MP3)", stt: "Speech recognition", sttOff: "unavailable", imported: "candidate(s) added to the Inbox",
    connect: "Connect Google account", allowWrite: "Allow Cahangir to write to Google Calendar (optional)", pasteHint: "After you allow access, the browser lands on a page that cannot load — paste the full URL from the address bar here:",
    finish: "Finish connecting", disconnect: "Disconnect", deleteImported: "Also delete imported data", syncNow: "Sync now", calendars: "Calendars",
    gmail: "Gmail analysis", log: "Log", notConfigured: "Google integration is not set up on the server (CAHANGIR_GOOGLE_CLIENT_ID).", connected: "Connected",
    undo: "Undo", reverted: "reverted", noHistory: "No plan changes.", done: "Done", needsConfirm: "Needs confirmation",
    whyConfirm: "Why", added: "added", pendingQ: "waiting for clarification",
  },
};

const toInput = (ms: number | null | undefined) => {
  if (!ms) return "";
  const d = new Date(ms);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
};
const parseJson = (s: any) => { try { return typeof s === "string" ? JSON.parse(s) : s; } catch { return null; } };
const SEV: Record<string, string> = { critical: "urgent", high: "high", medium: "", low: "ok" };

export const AssistantView: React.FC<Props> = ({ lang, config, data, onChanged, toast }) => {
  const t = L[lang];
  const prefs = { ...prefsFrom(config) };
  const ctx = { prefs, lang };
  const [tab, setTab] = useState<Tab>("ask");
  const [q, setQ] = useState("");
  const [answer, setAnswer] = useState<any>(null);
  const [busy, setBusy] = useState(false);
  const [edits, setEdits] = useState<Record<string, any>>({});
  const [preview, setPreview] = useState<{ title: string; plan: any; revision?: any; updated?: any[]; reasons?: string[]; proposalId?: string } | null>(null);
  const [gs, setGs] = useState<any>(null);
  const [auth, setAuth] = useState<{ auth_url: string; state: string } | null>(null);
  const [redirect, setRedirect] = useState("");
  const [allowWrite, setAllowWrite] = useState(false);
  const [glog, setGlog] = useState<any[]>([]);
  const [stt, setStt] = useState<any>(null);
  const now = Date.now();

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    try { await fn(); } catch (e) { toast("error", errText(e)); } finally { setBusy(false); }
  };
  const serverCall = async (method: "GET" | "POST" | "PUT" | "DELETE", path: string, body?: any, query?: any) => {
    const r = await api.serverApi(method, path, body, query);
    if (r.status >= 400) throw new Error(r.body?.detail?.message || (typeof r.body?.detail === "string" ? r.body.detail : `HTTP ${r.status}`));
    return r.body;
  };

  // ---------------- Ask ----------------
  const ask = () => {
    if (!q.trim()) return;
    const r = Intel.respond(q, data, Date.now(), ctx);
    setAnswer(r);
  };
  const runOperation = async (op: any) => {
    if (op.op === "create") {
      const src = { id: "src_text_" + Intel.hashStr(q + Date.now()), source_type: "text", title: q.slice(0, 80), content: q, status: "parsed" };
      const res = answer.data;
      const ops = Intel.ingestOps(res, src, data.proposals);
      ops.upsert.sources = [src];
      await applyOps(ops);
      // Clear items are added right away (hybrid autonomy); unclear ones wait in the Inbox.
      for (const c of res.candidates.filter((c: any) => c.auto_ok)) {
        const p = (ops.upsert.proposals || []).find((x: any) => x.id === c.proposal_id);
        if (p) await applyOps(Intel.acceptProposalOps(p, {}, { ...ctx, now: Date.now() }).ops);
      }
      toast("success", `${res.candidates.filter((c: any) => c.auto_ok).length} ${t.added}, ${res.candidates.filter((c: any) => !c.auto_ok).length} ${t.pendingQ}`);
      setAnswer(null); setQ("");
    } else if (op.op === "apply_plan") {
      setPreview({ title: answer.text, plan: op.plan, revision: op.revision });
    } else if (op.op === "complete_task") {
      const task = data.tasks.find((x) => x.id === op.task_id);
      if (task) await applyOps(Intel.completeTaskOps(task, data, { now: Date.now() }));
      setAnswer(null); setQ("");
    }
    onChanged();
  };
  const applyPreview = async () => {
    if (!preview) return;
    await applyOps(Intel.planOps(preview.plan, data.tasks, { ...ctx, now: Date.now(), blocks: data.blocks, revision: preview.revision, updated_blocks: preview.updated }));
    if (preview.proposalId) await applyOps({ upsert: { proposals: [{ id: preview.proposalId, status: "accepted" }] }, remove: {} });
    toast("success", t.done);
    setPreview(null); setAnswer(null);
    onChanged();
  };

  // ---------------- Inbox ----------------
  const pending = data.proposals.filter((p) => p.status === "pending" && !p.deleted).sort((a, b) => b.created_at - a.created_at);
  const accept = (p: any) => run(async () => {
    if (p.classification === "calendar_change") {
      const pl = parseJson(p.payload) || {};
      const r = Intel.replan({ type: pl.change === "cancelled" || pl.change === "deleted" ? "event_cancelled" : "event_changed", id: pl.event_id }, data, Date.now(), ctx);
      setPreview({ title: p.excerpt, plan: r.plan, revision: r.revision, reasons: r.reasons, proposalId: p.id });
      return;
    }
    const local = Intel.acceptProposalOps(p, edits[p.id] || {}, { ...ctx, now: Date.now() });
    if (local.error) throw new Error(local.error === "start_at" ? (lang === "en" ? "Add a time first." : "Əvvəlcə vaxt əlavə edin.") : "title");
    if (local.needs_server) {
      if (!window.confirm(`${t.needsConfirm}: ${p.excerpt}`)) return;
      await serverCall("POST", `/api/proposals/${p.id}/accept`, { confirm: true, overrides: edits[p.id] || {} });
      await api.triggerDeltaSync();
    } else {
      await applyOps(local.ops);
    }
    toast("success", t.done);
    onChanged();
  });
  const reject = (p: any) => run(async () => { await applyOps(Intel.rejectProposalOps(p)); onChanged(); });
  const setEdit = (id: string, k: string, v: any) => setEdits((e) => ({ ...e, [id]: { ...(e[id] || {}), [k]: v } }));

  // ---------------- Insights ----------------
  const conflicts = useMemo(() => Intel.detectConflicts(data, now, ctx), [data, config.planner_day_start, config.planner_day_end, lang]);
  const ranked = useMemo(() => Intel.rankTasks(data, now, ctx).slice(0, 7), [data, lang]);
  const avToday = useMemo(() => Intel.availability(data, now, Planner.addDays(Planner.sod(now), 1), { ...ctx, now }), [data, lang]);
  const learning = useMemo(() => Intel.learningReport(data.execution_logs, data.preferences, data.blocks, data.tasks, lang), [data, lang]);
  const quality = useMemo(() => Intel.evaluatePlan(data, now, ctx), [data]);
  const applyCal = (() => { const v = Intel.prefValue(data.preferences, "apply_calibration"); return v == null ? true : !!v; })();
  const learned = useMemo(() => learnedDurations(data, prefs, lang), [data, lang]);

  // ---------------- Import ----------------
  const importFile = (kind: "txt" | "audio") => run(async () => {
    const path = await api.pickIngestFile(kind);
    if (!path) return;
    const r = await api.ingestFile(path, kind);
    if (r.status >= 400) throw new Error(r.body?.detail?.message || `HTTP ${r.status}`);
    const res = Intel.ingestText(r.body.text, r.body.source, data, Date.now(), ctx);
    await applyOps(Intel.ingestOps(res, r.body.source, data.proposals));
    await api.triggerDeltaSync().catch(() => undefined);
    toast("success", `${res.candidates.length} ${t.imported}`);
    onChanged();
    setTab("inbox");
  });

  // ---------------- Google ----------------
  const loadGoogle = async () => {
    try {
      setGs(await serverCall("GET", "/api/google/status"));
      setGlog(await serverCall("GET", "/api/google/log", undefined, { limit: 20 }));
    } catch (e) { setGs({ error: errText(e) }); }
  };
  useEffect(() => { if (tab === "google") loadGoogle(); if (tab === "import") serverCall("GET", "/api/ingest/stt").then(setStt).catch((e) => setStt({ available: false, detail: errText(e) })); }, [tab]);

  // ---------------- History ----------------
  const revisions = data.plan_revisions.filter((r) => !r.deleted).sort((a, b) => b.created_at - a.created_at).slice(0, 30);
  const undo = (rev: any) => run(async () => {
    const ops = Intel.undoOps(rev, data.blocks, data.tasks, { ...ctx, now: Date.now() });
    await applyOps(ops);
    if (ops.skipped?.length) toast("warning", `${ops.skipped.length} session(s) already worked on were kept.`);
    onChanged();
  });

  const planPreview = preview && (
    <div className="card col">
      <b>{preview.title}</b>
      {(preview.reasons || []).map((r, i) => <div className="muted" key={i}>ℹ {r}</div>)}
      {preview.plan.remove.map((id: string) => { const b = data.blocks.find((x) => x.id === id); return b ? <div key={id} className="muted">− {fmtWhen(b.start_at, lang)} {data.tasks.find((x) => x.id === b.task_id)?.title}</div> : null; })}
      {preview.plan.add.map((b: any) => <div key={b.id}>+ {fmtWhen(b.start_at, lang)}–{fmtClock(b.end_at)} {data.tasks.find((x) => x.id === b.task_id)?.title} <span className="muted">({b.reason})</span></div>)}
      {preview.plan.conflicts.map((c: any, i: number) => <div key={i} className="conflict">{c.message}</div>)}
      <div className="row" style={{ justifyContent: "flex-end" }}>
        <button className="btn-secondary" onClick={() => setPreview(null)}><X size={14} /></button>
        <button className="btn-primary" disabled={busy} onClick={() => run(applyPreview)}><Check size={14} /> {t.apply}</button>
      </div>
    </div>
  );

  return (
    <div className="content-view">
      <div className="tabs">
        {(["ask", "inbox", "insights", "import", "google", "history"] as Tab[]).map((k) => (
          <button key={k} className={`tab ${tab === k ? "on" : ""}`} onClick={() => setTab(k)}>
            {t[k]}{k === "inbox" && pending.length ? ` (${pending.length})` : ""}{k === "insights" && conflicts.filter((c: any) => c.severity === "critical" || c.severity === "high").length ? " ⚠" : ""}
          </button>
        ))}
      </div>
      {planPreview}

      {tab === "ask" && (
        <div className="col">
          <div className="row">
            <input type="text" className="grow" value={q} placeholder={t.askPh} onChange={(e) => setQ(e.target.value)} onKeyDown={(e) => e.key === "Enter" && ask()} />
            <button className="btn-primary" onClick={ask}><MessageCircleQuestion size={15} /> {t.send}</button>
          </div>
          {answer && (
            <div className="card col">
              <div style={{ whiteSpace: "pre-wrap" }}>{answer.text}</div>
              {answer.question && <div className="conflict">❓ {answer.question}</div>}
              {answer.items && answer.intent === "most_important" && answer.items.map((x: any) => <div key={x.task_id} className="muted">• {x.title} — {x.why}</div>)}
              {answer.operation?.op === "create" && answer.data.candidates.map((c: any) => (
                <div key={c.proposal_id} className="item">
                  <span className={`pill ${c.kind === "event" ? "event" : ""}`}>{c.kind}</span>
                  <div className="grow">
                    <div className="title">{c.item.title}</div>
                    <div className="muted">
                      {c.item.deadline ? fmtWhen(c.item.deadline, lang) : c.item.start_at ? fmtWhen(c.item.start_at, lang) : ""}
                      {c.item.estimated_minutes ? " · " + fmtMinutes(c.item.estimated_minutes, lang) : ""} · {t.conf} {Math.round(c.confidence * 100)}%
                      {c.ambiguity.length ? " · " + c.ambiguity.join(", ") : ""}
                    </div>
                  </div>
                  {c.auto_ok ? <span className="pill ok">✓</span> : <span className="pill high">?</span>}
                </div>
              ))}
              {answer.operation && (
                <div className="row" style={{ justifyContent: "flex-end" }}>
                  {answer.requires_confirmation && <span className="muted">{t.needsConfirm}</span>}
                  <button className="btn-primary" disabled={busy} onClick={() => run(() => runOperation(answer.operation))}><Check size={14} /> {answer.operation.op === "create" ? t.apply : t.confirm}</button>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {tab === "inbox" && (
        <div className="col">
          {!pending.length && <div className="muted"><Inbox size={14} /> {t.noPending}</div>}
          {pending.map((p) => {
            const pl = parseJson(p.payload) || {};
            const rs = parseJson(p.reasons) || {};
            const e = edits[p.id] || {};
            return (
              <div className="item" key={p.id}>
                <span className={`pill ${p.kind === "cancellation" ? "urgent" : p.kind === "event" ? "event" : ""}`}>{p.classification || p.kind}</span>
                <div className="grow col">
                  <div className="title">{pl.title || p.excerpt}</div>
                  <div className="muted">{t.source}: {p.source_type}{p.source_ref ? ` (${p.source_ref.slice(0, 40)})` : ""} · {t.conf} {Math.round(p.confidence * 100)}% · {t.match}: {p.match_kind}</div>
                  {p.excerpt && <div className="muted" style={{ fontStyle: "italic" }}>“{p.excerpt.slice(0, 300)}”</div>}
                  {(rs.questions || []).map((x: string, i: number) => <div key={i} className="conflict">❓ {x}</div>)}
                  {(rs.ambiguity || rs.uncertain || []).length > 0 && <div className="muted">⚠ {(rs.ambiguity || rs.uncertain).join(", ")}</div>}
                  {p.classification === "calendar_change" && <div className="muted">{(pl.affected_block_ids || []).length} session(s) affected</div>}
                  {(p.kind === "task" || p.kind === "event") && (
                    <div className="form-grid">
                      <label>{lang === "en" ? "Title" : "Ad"}<input type="text" value={e.title ?? pl.title ?? ""} onChange={(ev) => setEdit(p.id, "title", ev.target.value)} /></label>
                      {p.kind === "task" ? (
                        <>
                          <label>{lang === "en" ? "Deadline" : "Son tarix"}<input type="datetime-local" value={toInput(e.deadline ?? pl.deadline)} onChange={(ev) => setEdit(p.id, "deadline", ev.target.value ? new Date(ev.target.value).getTime() : null)} /></label>
                          <label>{lang === "en" ? "Estimate (min)" : "Müddət (dəq)"}<input type="number" min={5} step={5} value={e.estimated_minutes ?? pl.estimated_minutes ?? ""} onChange={(ev) => setEdit(p.id, "estimated_minutes", ev.target.value ? +ev.target.value : null)} /></label>
                        </>
                      ) : (
                        <label>{lang === "en" ? "Start" : "Başlama"}<input type="datetime-local" value={toInput(e.start_at ?? pl.start_at)} onChange={(ev) => setEdit(p.id, "start_at", ev.target.value ? new Date(ev.target.value).getTime() : null)} /></label>
                      )}
                    </div>
                  )}
                </div>
                <div className="col">
                  <button className="btn-primary btn-small" disabled={busy} onClick={() => accept(p)}><Check size={13} /> {p.classification === "calendar_change" ? t.replan : t.accept}</button>
                  <button className="btn-secondary btn-small" disabled={busy} onClick={() => reject(p)}><X size={13} /> {t.reject}</button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {tab === "insights" && (
        <div className="col">
          <b>{t.conflicts}</b>
          {!conflicts.length && <div className="muted">{t.noConflicts}</div>}
          {conflicts.slice(0, 20).map((c: any) => (
            <div key={c.id} className="conflict">
              <span className={`pill ${SEV[c.severity]}`}>{c.severity}</span> {c.message}
              <div className="muted">{c.why}</div>
              {c.solutions.map((s: any, i: number) => <div key={i} className="muted">→ {s.message}{s.consequence ? ` (${s.consequence})` : ""}{s.requires_confirmation ? " ✋" : ""}</div>)}
            </div>
          ))}
          <b>{t.priorities}</b>
          {ranked.map((x: any) => <div key={x.task.id} className="item"><span className="pill">{x.p.class}</span><div className="grow"><div className="title">{x.task.title}</div><div className="muted">{x.p.explanation}</div></div></div>)}
          <b>{t.availability}</b>
          <div className="muted">focus {fmtMinutes(avToday.totals.focus, lang)} · short {fmtMinutes(avToday.totals.short, lang)} · low-effort {fmtMinutes(avToday.totals.low_effort, lang)}</div>
          {avToday.segments.filter((s: any) => ["focus", "short", "low_effort", "busy", "tentative", "transition", "planned"].includes(s.kind)).map((s: any, i: number) => (
            <div key={i} className="muted">{fmtClock(s.start)}–{fmtClock(s.end)} {s.kind}{s.title ? ` · ${s.title}` : ""}{s.uncertain ? " (?)" : ""}</div>
          ))}
          {avToday.notes.map((n: string, i: number) => <div key={i} className="muted">ℹ {n}</div>)}
          <b>{t.learning}</b>
          {learning.lines.length ? learning.lines.map((l: any) => <div key={l.category} className="muted">• {l.text}</div>) : <div className="muted">—</div>}
          {Object.keys(learned.notes).map((id) => <div key={id} className="muted">⏱ {data.tasks.find((x) => x.id === id)?.title}: {learned.notes[id]}</div>)}
          <label className="row"><input type="checkbox" checked={applyCal} onChange={(e) => run(async () => { await applyOps(Intel.preferenceOps("apply_calibration", e.target.checked)); onChanged(); })} /> {t.applyCal}</label>
          <div className="row"><button className="btn-secondary btn-small" onClick={() => window.confirm(t.reset + "?") && run(async () => { await applyOps(Intel.preferenceOps("learning_reset_at", Date.now())); onChanged(); })}>{t.reset}</button></div>
          <b>{t.quality}</b>
          <div className="muted">hard violations {quality.hard_violations} · deadlines met {Math.round(quality.deadline_compliance * 100)}% · fragments {quality.fragments} · max/day {fmtMinutes(quality.max_daily_minutes, lang)} · switches/day {quality.context_switches_per_day}</div>
        </div>
      )}

      {tab === "import" && (
        <div className="col">
          <div className="row">
            <button className="btn-primary" disabled={busy} onClick={() => importFile("txt")}><FileText size={15} /> {t.pickTxt}</button>
            <button className="btn-secondary" disabled={busy || !stt?.available} onClick={() => importFile("audio")}><FileAudio size={15} /> {t.pickAudio}</button>
          </div>
          <div className="muted">{t.stt}: {stt ? (stt.available ? `${stt.backend} (${stt.model}, ${stt.language})` : `${t.sttOff} — ${stt.detail}`) : "…"}</div>
        </div>
      )}

      {tab === "google" && (
        <div className="col">
          {gs?.error && <div className="danger-box">{gs.error}</div>}
          {gs && !gs.error && !gs.configured && <div className="muted">{t.notConfigured}</div>}
          {gs && gs.configured && !gs.connected && (
            <div className="card col">
              {gs.status === "revoked" && <div className="danger-box">{gs.status_detail}</div>}
              <label className="row"><input type="checkbox" checked={allowWrite} onChange={(e) => setAllowWrite(e.target.checked)} /> {t.allowWrite}</label>
              <div className="row"><button className="btn-primary" onClick={() => run(async () => { const a = await serverCall("POST", "/api/google/connect/start", { calendar_write: allowWrite }); setAuth(a); await api.openGoogleConsent(a.auth_url).catch(() => undefined); })}><Link2 size={14} /> {t.connect}</button></div>
              {auth && (
                <>
                  <div className="muted">{t.pasteHint}</div>
                  <input type="text" value={redirect} placeholder={auth.auth_url.slice(0, 60) + "…"} onChange={(e) => setRedirect(e.target.value)} />
                  <div className="row"><button className="btn-primary" disabled={!redirect} onClick={() => run(async () => { await serverCall("POST", "/api/google/connect/finish", { redirect_url: redirect, state: auth.state }); setAuth(null); setRedirect(""); await loadGoogle(); })}><Check size={14} /> {t.finish}</button></div>
                </>
              )}
            </div>
          )}
          {gs?.connected && (
            <div className="card col">
              <div><b>{t.connected}:</b> {gs.email} {gs.calendar_write ? "· calendar write ✓" : "· read-only"}</div>
              <div className="muted">Calendar: {gs.mode.calendar} · Gmail: {gs.mode.gmail}</div>
              <b>{t.calendars}</b>
              {gs.calendars.map((c: any) => (
                <label key={c.calendar_id} className="row">
                  <input type="checkbox" checked={!!c.selected} onChange={(e) => run(async () => { await serverCall("PUT", `/api/google/calendars/${encodeURIComponent(c.calendar_id)}`, { selected: e.target.checked }); await loadGoogle(); })} />
                  {c.summary} {c.primary_cal ? "★" : ""} <span className="muted">{c.last_sync ? fmtWhen(c.last_sync, lang) : ""} {c.status !== "ok" ? c.status_detail : ""}</span>
                </label>
              ))}
              <label className="row"><input type="checkbox" checked={gs.gmail_enabled} onChange={(e) => run(async () => { await serverCall("PUT", "/api/google/settings", { gmail_enabled: e.target.checked }); await loadGoogle(); })} /> {t.gmail}</label>
              <div className="row">
                <button className="btn-secondary" disabled={busy} onClick={() => run(async () => { await serverCall("POST", "/api/google/sync"); await api.triggerDeltaSync(); await loadGoogle(); onChanged(); })}><RefreshCw size={14} /> {t.syncNow}</button>
                <button className="btn-secondary" onClick={() => { if (!window.confirm(t.disconnect + "?")) return; const del = window.confirm(t.deleteImported + "?"); run(async () => { await serverCall("POST", "/api/google/disconnect", { confirm: true, revoke: true, delete_imported: del }); await loadGoogle(); }); }}>{t.disconnect}</button>
              </div>
              <b>{t.log}</b>
              {glog.map((l) => <div key={l.id} className="muted">{fmtWhen(l.at, lang)} {l.service}/{l.action}: {l.outcome} {l.detail}</div>)}
            </div>
          )}
        </div>
      )}

      {tab === "history" && (
        <div className="col">
          {!revisions.length && <div className="muted">{t.noHistory}</div>}
          {revisions.map((r) => (
            <div key={r.id} className="item">
              <div className="grow"><div className="title">{r.summary}</div><div className="muted">{fmtWhen(r.created_at, lang)} · {r.trigger}{r.reverted ? ` · ${t.reverted}` : ""}</div></div>
              {!r.reverted && <button className="btn-secondary btn-small" disabled={busy} onClick={() => undo(r)}><Undo2 size={13} /> {t.undo}</button>}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};
