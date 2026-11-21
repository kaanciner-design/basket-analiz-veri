// Pota canlı skor ara sunucusu.
// GET /canli -> {"guncelleme_utc", "maclar": {mac_id: {durum, saat, periyot, ev_sayi, dep_sayi}}}
// NBA: ESPN'in (resmi olmayan, ücretsiz) skor servisi. EuroLeague: resmi EuroLeague API'si.
// Yanıt 30 sn önbellekte tutulur: kullanıcı sayısından bağımsız olarak kaynaklara giden istek sabittir.
// Kaynak cevap vermezse o lig boş kalır; uygulama canlı skoru gizler (sonuç yine günlük sistemden gelir).

const PUBLIC = "https://raw.githubusercontent.com/kaanciner-design/basket-analiz-public/main";
const ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball";
const ESPN_LEAGUES = { basketball_nba: "nba", basketball_nbl: "nbl" };
const LIVE_TTL = 30;
const OUR_TTL = 300;
const TIPOFF_TOLERANCE_MS = 45 * 60 * 1000;
const MIN_SIMILARITY = 0.45;

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname !== "/canli") return new Response("Not found", { status: 404 });
    const cache = caches.default;
    const key = new Request(url.origin + "/canli", { method: "GET" });
    const hit = await cache.match(key);
    if (hit) return hit;
    let body;
    try {
      body = await build();
    } catch (e) {
      body = { guncelleme_utc: new Date().toISOString(), maclar: {} };
    }
    const resp = new Response(JSON.stringify(body), {
      headers: {
        "content-type": "application/json; charset=utf-8",
        "cache-control": `public, max-age=${LIVE_TTL}`,
        "access-control-allow-origin": "*",
      },
    });
    ctx.waitUntil(cache.put(key, resp.clone()));
    return resp;
  },
};

async function build() {
  const ours = await ourMatches();
  const leagues = new Set(ours.map((m) => m.lig));
  const sources = {};
  await Promise.all([
    ...Object.entries(ESPN_LEAGUES).filter(([l]) => leagues.has(l)).map(async ([l, slug]) => (sources[l] = await espn(slug))),
    leagues.has("basketball_euroleague") ? euroleague().then((g) => (sources.basketball_euroleague = g)) : null,
  ]);
  const maclar = {};
  for (const m of ours) {
    const g = bestMatch(m, sources[m.lig] || []);
    if (g) maclar[m.mac_id] = { durum: g.state, saat: g.clock, periyot: g.period, ev_sayi: g.h, dep_sayi: g.a };
  }
  return { guncelleme_utc: new Date().toISOString(), maclar };
}

async function ourMatches() {
  const now = Date.now();
  const lists = await Promise.all(
    ["bugun.json", "gecmis.json"].map((f) =>
      fetch(`${PUBLIC}/${f}`, { cf: { cacheTtl: OUR_TTL, cacheEverything: true } })
        .then((r) => (r.ok ? r.json() : { maclar: [] }))
        .catch(() => ({ maclar: [] })),
    ),
  );
  const seen = new Set();
  const out = [];
  for (const list of lists) {
    for (const m of list.maclar || []) {
      const start = Date.parse(m.baslama_utc);
      if (seen.has(m.mac_id) || Math.abs(start - now) > 30 * 3600 * 1000) continue;
      seen.add(m.mac_id);
      out.push({ mac_id: m.mac_id, lig: m.lig, ev: m.ev_sahibi, dep: m.deplasman, start });
    }
  }
  return out;
}

async function espn(slug) {
  try {
    const r = await fetch(`${ESPN}/${slug}/scoreboard`, { cf: { cacheTtl: LIVE_TTL, cacheEverything: true } });
    if (!r.ok) return [];
    const data = await r.json();
    return (data.events || []).flatMap((ev) => {
      const comp = (ev.competitions || [])[0] || {};
      const t = Object.fromEntries((comp.competitors || []).map((c) => [c.homeAway, c]));
      const st = (ev.status || {}).type || {};
      if (!t.home || !t.away) return [];
      return [{
        start: Date.parse(ev.date),
        home: t.home.team?.displayName || "",
        away: t.away.team?.displayName || "",
        h: Number(t.home.score ?? 0),
        a: Number(t.away.score ?? 0),
        state: st.state || "pre", // pre | in | post
        period: Number(ev.status?.period ?? 0),
        clock: st.state === "in" ? (ev.status.displayClock || "") : (st.shortDetail || ""),
      }];
    });
  } catch (e) {
    return [];
  }
}

async function euroleague() {
  const now = new Date();
  const season = now.getUTCMonth() >= 6 ? now.getUTCFullYear() : now.getUTCFullYear() - 1;
  try {
    const r = await fetch(`https://api-live.euroleague.net/v2/competitions/E/seasons/E${season}/games?limit=1000`, {
      cf: { cacheTtl: LIVE_TTL, cacheEverything: true },
    });
    if (!r.ok) return [];
    const data = await r.json();
    const t = Date.now();
    return (data.data || []).flatMap((g) => {
      if (!g.utcDate || !g.local || !g.road) return [];
      const start = Date.parse(g.utcDate);
      if (Math.abs(start - t) > 30 * 3600 * 1000) return [];
      const h = Number(g.local.score ?? 0), a = Number(g.road.score ?? 0);
      const state = g.played ? "post" : start <= t && h + a > 0 ? "in" : "pre";
      return [{
        start, h, a, state, period: 0, clock: g.played ? "Final" : "",
        home: g.local.club?.editorialName || g.local.club?.name || "",
        away: g.road.club?.editorialName || g.road.club?.name || "",
      }];
    });
  } catch (e) {
    return [];
  }
}

function bestMatch(m, games) {
  let best = null;
  let bestSim = 0;
  for (const g of games) {
    if (Math.abs(g.start - m.start) > TIPOFF_TOLERANCE_MS) continue;
    const sim = (similarity(m.ev, g.home) + similarity(m.dep, g.away)) / 2;
    if (sim > bestSim) [best, bestSim] = [g, sim];
  }
  return bestSim >= MIN_SIMILARITY ? best : null;
}

const DROP = new Set(["fc", "sk", "kk", "bc", "jk", "club", "basket", "basketball", "the", "istanbul", "belgrade",
  "athens", "piraeus", "kaunas", "munich", "munchen", "milan", "milano", "tel", "aviv"]);
const SPONSOR = /\b(mozzart|meridianbet|meridian|bet\w*|tarfin|fuzul|rapyd|aktor|ibi|kosner|ldlc|armani|segafredo|nis|beko)\b/gi;
function fold(name) {
  return name
    .replace(/ı/g, "i").replace(/İ/g, "I")
    .normalize("NFKD").replace(/[̀-ͯ]/g, "")
    .replace(SPONSOR, " ")
    .toLowerCase().replace(/[^a-z0-9 ]/g, " ")
    .split(/\s+/).filter((w) => w && !DROP.has(w)).join(" ");
}
function similarity(a, b) {
  const fa = fold(a), fb = fold(b);
  if (fa && fb && (fa.includes(fb) || fb.includes(fa))) return 1;
  const grams = (s) => { const g = []; for (let i = 0; i < s.length - 1; i++) g.push(s.slice(i, i + 2)); return g; };
  const ga = grams(fa), gb = grams(fb);
  if (!ga.length || !gb.length) return 0;
  const pool = [...gb];
  let common = 0;
  for (const x of ga) { const i = pool.indexOf(x); if (i >= 0) { common++; pool.splice(i, 1); } }
  return (2 * common) / (ga.length + gb.length);
}
