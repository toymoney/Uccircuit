// uc-watchdog: makes sure GitHub actually runs toymoney/Uccircuit's daily.yml (S1 + S2 + uc-radar).
// Runs every 5 minutes on Cloudflare's clock (Mon-Fri 08:30-17:25 IST; Cloudflare cron "*/5 3-11 * * MON-FRI" (on Cloudflare 1 = Sunday, so never write 1-5)). Silent when all is well.
// Secrets (Cloudflare dashboard > Workers > uc-watchdog > Settings > Variables and Secrets):
//   GH_TOKEN            GitHub fine-grained token, repo toymoney/Uccircuit only, permission "Actions: Read and write"
//   TELEGRAM_BOT_TOKEN  same bot as the scanners
//   TELEGRAM_CHAT_ID    same chat as the scanners
const REPO = "toymoney/Uccircuit";
const WF = "daily.yml";
const API = "https://api.github.com";
const MORNING_FROM = 8 * 60 + 50;   // 08:50 IST: if GitHub has not started the morning run by now, start it
const MORNING_TO = 15 * 60 + 10;    // after 15:10 a restart is pointless (alerts stop 15:15)
const EOD_FROM = 16 * 60 + 5;       // 16:05 IST: GitHub's EOD cron is 15:48 (+16:18 backup)
const EOD_TO = 16 * 60 + 50;
const EOD_RUN_AFTER = 15 * 60 + 30; // runs created after 15:30 IST count as EOD runs
const MAX_RESTARTS = 3;             // per morning
const ACTIVE = new Set(["queued", "in_progress", "waiting", "pending", "requested"]);

const ist = (d) => new Date(d.getTime() + 330 * 60000);           // shift so getUTC* reads IST
const istMin = (d) => { const x = ist(d); return x.getUTCHours() * 60 + x.getUTCMinutes(); };
const hhmm = (d) => { const x = ist(d); return `${String(x.getUTCHours()).padStart(2, "0")}:${String(x.getUTCMinutes()).padStart(2, "0")}`; };

async function gh(env, path, opts = {}) {
  const r = await fetch(API + path, {
    ...opts,
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`, Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "uc-watchdog", ...(opts.headers || {}),
    },
  });
  if (r.status >= 400) throw new Error(`GitHub ${opts.method || "GET"} ${path} -> HTTP ${r.status}: ${(await r.text()).slice(0, 200)}`);
  return r.status === 204 ? null : r.json();
}

async function tg(env, text) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return;
  await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ chat_id: env.TELEGRAM_CHAT_ID, text }),
  });
}

const dispatch = (env, mode) => gh(env, `/repos/${REPO}/actions/workflows/${WF}/dispatches`,
  { method: "POST", body: JSON.stringify({ ref: "main", inputs: { mode } }) });

export async function check(env, now = new Date()) {
  const m = istMin(now);
  const inMorning = m >= MORNING_FROM && m <= MORNING_TO;
  const inEod = m >= EOD_FROM && m <= EOD_TO;
  if (!inMorning && !inEod) return "outside check windows";
  if (!env.GH_TOKEN) return "GH_TOKEN secret not set";

  let runs, wf;
  try {
    wf = await gh(env, `/repos/${REPO}/actions/workflows/${WF}`);
    const midnightIstUtc = new Date(Date.UTC(ist(now).getUTCFullYear(), ist(now).getUTCMonth(), ist(now).getUTCDate()) - 330 * 60000);
    const data = await gh(env, `/repos/${REPO}/actions/workflows/${WF}/runs?per_page=100&created=${encodeURIComponent(">=" + midnightIstUtc.toISOString())}`);
    runs = data.workflow_runs.filter((r) => new Date(r.created_at) >= midnightIstUtc);
  } catch (e) {
    // say it once a morning (first check) and once in the EOD window, not every 5 minutes
    if ((m >= MORNING_FROM && m < MORNING_FROM + 5) || (m >= EOD_FROM && m < EOD_FROM + 5))
      await tg(env, `⚠️ Watchdog can't read GitHub (${String(e.message).slice(0, 120)}). The GitHub token in Cloudflare may have expired.`);
    return String(e);
  }

  // GitHub switches scheduled workflows off after 60 days without repo activity: switch it back on
  if (wf.state && wf.state !== "active") {
    await gh(env, `/repos/${REPO}/actions/workflows/${WF}/enable`, { method: "PUT" });
    await tg(env, `⚠️ GitHub had switched the daily workflow off (${wf.state}). Watchdog switched it back on at ${hhmm(now)}.`);
  }

  const created = (r) => istMin(new Date(r.created_at));
  // each run is named "daily <morning|eod|check> (<event>)"; GitHub can deliver a morning cron hours late,
  // so the name, not the time, says what a run is. Runs from before the naming fall back to the time rule.
  const modeOf = (r) => {
    const m = /^daily (morning|eod|check)\b/.exec(r.display_title || "");
    return m ? m[1] : (created(r) < EOD_RUN_AFTER ? "morning" : "eod");
  };
  const morning = runs.filter((r) => modeOf(r) === "morning");
  const eod = runs.filter((r) => modeOf(r) === "eod");
  // an unnamed hand-started 'check' run finishes in about a minute; it must not count as the day's morning run
  const realMorning = morning.filter((r) => /^daily morning/.test(r.display_title || "") || r.event === "schedule" ||
    ACTIVE.has(r.status) || (new Date(r.updated_at) - new Date(r.run_started_at || r.created_at)) > 10 * 60000);

  if (inMorning) {
    if (morning.some((r) => ACTIVE.has(r.status))) return "morning run active";
    if (!realMorning.length) {
      await dispatch(env, "morning");
      await tg(env, `⚠️ GitHub did not start the morning run (S1, S2, radar). Watchdog started it at ${hhmm(now)}.`);
      return "started morning";
    }
    const last = realMorning.sort((a, b) => new Date(b.created_at) - new Date(a.created_at))[0];
    if (last.conclusion === "success" || last.conclusion === "skipped") return "morning finished ok";
    const restarts = realMorning.filter((r) => r.event === "workflow_dispatch").length;
    if (restarts < MAX_RESTARTS) {
      await dispatch(env, "morning");
      await tg(env, `⚠️ Morning run stopped (${last.conclusion}) at ${hhmm(new Date(last.updated_at))}. Watchdog restarted it at ${hhmm(now)} (it resumes where it stopped).`);
      return "restarted morning";
    }
    if (new Date(now) - new Date(last.updated_at) < 5 * 60000)
      await tg(env, `❌ Morning run stopped again (${last.conclusion}) after ${MAX_RESTARTS} restarts. Not restarting any more today: please look at GitHub Actions.`);
    return "gave up";
  }

  if (inEod) {
    if (eod.some((r) => ACTIVE.has(r.status) || r.conclusion === "success")) return "eod ok";
    if (eod.length >= 2) return "eod failed twice";
    await dispatch(env, "eod");
    await tg(env, eod.length
      ? `⚠️ EOD run failed (${eod[0].conclusion}). Watchdog restarted it at ${hhmm(now)}.`
      : `⚠️ GitHub did not start the EOD run. Watchdog started it at ${hhmm(now)}.`);
    return "started eod";
  }
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(check(env, new Date(event.scheduledTime)).then((r) => console.log(r)).catch((e) => console.log("error", e)));
  },
  async fetch() {
    return new Response("uc-watchdog: checks toymoney/Uccircuit daily.yml every 5 min, Mon-Fri 08:50-15:10 and 16:05-16:50 IST.\n");
  },
};
