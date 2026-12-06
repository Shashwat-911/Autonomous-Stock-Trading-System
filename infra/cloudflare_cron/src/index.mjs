/**
 * Cloudflare Worker Cron Scheduler for Autonomous-Stock-Trading-System.
 *
 * Replaces unreliable GitHub `on: schedule` crons for:
 * 1. Keeping Render awake during US market operating hours (07:00-18:59 ET, Mon-Fri)
 * 2. Dispatching EOD reporting (`trading_bot.yml`, mode=report) at 17:30 ET Mon-Fri
 * 3. Dispatching daily isolated evidence & shadow (`research_isolated.yml`) at 18:40 ET Mon-Fri
 * 4. Dispatching weekly research (`research_isolated.yml`, weekly=true) Saturdays at 14:00 UTC
 */

const NEW_YORK_FORMATTER = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  weekday: "short",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

const WEEKDAYS = new Set(["Mon", "Tue", "Wed", "Thu", "Fri"]);
const SATURDAY_CRONS = new Set(["0 14 * * SAT", "0 14 * * 7", "0 14 * * 6"]);

export function getNewYorkParts(date) {
  const parts = {};
  for (const part of NEW_YORK_FORMATTER.formatToParts(date)) {
    if (part.type !== "literal") {
      parts[part.type] = part.value;
    }
  }
  const hour = Number.parseInt(parts.hour, 10);
  const minute = Number.parseInt(parts.minute, 10);
  return {
    weekday: parts.weekday,
    dateStr: `${parts.year}-${parts.month}-${parts.day}`,
    hour,
    minute,
    isWeekday: WEEKDAYS.has(parts.weekday),
    isSaturday: parts.weekday === "Sat",
  };
}

export function planCronActions(cronExpr, scheduledTimeMs) {
  const ny = getNewYorkParts(new Date(scheduledTimeMs));
  const actions = [];

  if (SATURDAY_CRONS.has(cronExpr)) {
    if (ny.isSaturday) {
      actions.push({
        type: "dispatch_github",
        workflow: "research_isolated.yml",
        ref: "main",
        inputs: { weekly: "true" },
        reason: "weekly_saturday_research",
      });
    }
    return { ny, actions };
  }

  if (!ny.isWeekday) {
    return { ny, actions };
  }

  if (ny.hour >= 7 && ny.hour < 19) {
    actions.push({ type: "wake_render" });
  }

  if (ny.hour === 17 && ny.minute >= 30 && ny.minute < 40) {
    actions.push({
      type: "dispatch_github",
      workflow: "trading_bot.yml",
      ref: "main",
      inputs: { mode: "report" },
      reason: "daily_eod_report",
    });
  }

  if (ny.hour === 18 && ny.minute >= 40 && ny.minute < 50) {
    actions.push({
      type: "dispatch_github",
      workflow: "research_isolated.yml",
      ref: "main",
      inputs: { weekly: "false" },
      reason: "daily_isolated_research",
    });
  }

  return { ny, actions };
}

async function wakeRender(env, ny) {
  const renderUrl = (env.RENDER_URL || "https://autonomous-stock-trader.onrender.com").replace(/\/+$/, "");
  const startMs = Date.now();
  try {
    const res = await fetch(`${renderUrl}/health`, {
      method: "GET",
      headers: { "User-Agent": "autotrader-cloudflare-cron" },
      signal: AbortSignal.timeout(90_000),
    });
    await res.body?.cancel();

    let statusSummary = null;
    if (res.ok && ((ny.hour === 7 && ny.minute < 10) || (ny.hour >= 9 && ny.hour < 16))) {
      const statusRes = await fetch(`${renderUrl}/status`, {
        method: "GET",
        headers: { "User-Agent": "autotrader-cloudflare-cron" },
        signal: AbortSignal.timeout(15_000),
      });
      if (statusRes.ok) {
        const data = await statusRes.json();
        statusSummary = {
          runner_state: data.runner_state ?? null,
          market_clock: data.market_clock ?? null,
          private_configured: Boolean(data.private_evidence?.configured),
        };
      } else {
        await statusRes.body?.cancel();
      }
    }

    const logEntry = {
      event: "render_keepalive",
      ok: res.ok,
      http_status: res.status,
      elapsed_ms: Date.now() - startMs,
      ny_date: ny.dateStr,
      ny_time: `${String(ny.hour).padStart(2, "0")}:${String(ny.minute).padStart(2, "0")}`,
      status_summary: statusSummary,
    };
    if (res.ok) {
      console.log(JSON.stringify(logEntry));
    } else {
      console.error(JSON.stringify(logEntry));
    }
    return logEntry;
  } catch (err) {
    const logEntry = {
      event: "render_keepalive_error",
      ok: false,
      elapsed_ms: Date.now() - startMs,
      error: err instanceof Error ? err.message : String(err),
    };
    console.error(JSON.stringify(logEntry));
    return logEntry;
  }
}

async function dispatchGithubWorkflow(env, action) {
  const token = (env.GITHUB_DISPATCH_TOKEN || "").trim();
  if (!token) {
    const skipped = {
      event: "github_dispatch_skipped",
      reason: "missing_GITHUB_DISPATCH_TOKEN",
      workflow: action.workflow,
      trigger_reason: action.reason,
    };
    console.log(JSON.stringify(skipped));
    return skipped;
  }

  const owner = env.GITHUB_OWNER || "Shashwat-911";
  const repo = env.GITHUB_REPO || "Autonomous-Stock-Trading-System";
  const url = `https://api.github.com/repos/${owner}/${repo}/actions/workflows/${action.workflow}/dispatches`;

  try {
    const res = await fetch(url, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/vnd.github+json",
        "User-Agent": "autotrader-cloudflare-cron",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ ref: action.ref, inputs: action.inputs }),
      signal: AbortSignal.timeout(20_000),
    });

    if (res.ok) {
      await res.body?.cancel();
      const okEntry = {
        event: "github_dispatch_ok",
        http_status: res.status,
        workflow: action.workflow,
        trigger_reason: action.reason,
        inputs: action.inputs,
      };
      console.log(JSON.stringify(okEntry));
      return okEntry;
    }

    const detail = (await res.text()).slice(0, 200);
    const errEntry = {
      event: "github_dispatch_failed",
      http_status: res.status,
      workflow: action.workflow,
      trigger_reason: action.reason,
      detail,
    };
    console.error(JSON.stringify(errEntry));
    return errEntry;
  } catch (err) {
    const errEntry = {
      event: "github_dispatch_error",
      workflow: action.workflow,
      trigger_reason: action.reason,
      error: err instanceof Error ? err.message : String(err),
    };
    console.error(JSON.stringify(errEntry));
    return errEntry;
  }
}

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return Response.json({ status: "ok", role: "autotrader-scheduler" });
    }
    return new Response("Not Found", { status: 404 });
  },

  async scheduled(controller, env, ctx) {
    const { ny, actions } = planCronActions(controller.cron, controller.scheduledTime);
    if (actions.length === 0) {
      console.log(
        JSON.stringify({
          event: "cron_noop",
          cron: controller.cron,
          ny_weekday: ny.weekday,
          ny_hour: ny.hour,
          ny_minute: ny.minute,
        })
      );
      return;
    }

    const work = Promise.all(
      actions.map((action) =>
        action.type === "wake_render"
          ? wakeRender(env, ny)
          : dispatchGithubWorkflow(env, action)
      )
    );
    ctx.waitUntil(work);
    await work;
  },
};
