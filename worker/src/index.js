// Maç Analiz canlı skor ara sunucusu.
// GET /canli -> {"guncelleme_utc", "kaynak", "maclar": {mac_id: {durum, dakika, ev_gol, dep_gol}}}
// ESPN'in (resmi olmayan, ücretsiz) skor servisinden 7 ligi alır, bizim maç kimliklerimize eşler.
// Yanıt 30 sn önbellekte tutulur: kullanıcı sayısından bağımsız olarak ESPN'e giden istek sabittir.
// ESPN cevap vermezse boş liste döner; uygulama canlı skoru gizler (maç sonucu yine günlük sistemden gelir).

const PUBLIC = "https://raw.githubusercontent.com/kaanciner-design/mac-analiz-public/main";
const ESPN = "https://site.api.espn.com/apis/site/v2/sports/soccer";
const LEAGUES = {
  soccer_turkey_super_league: "tur.1",
  soccer_epl: "eng.1",
  soccer_spain_la_liga: "esp.1",
  soccer_italy_serie_a: "ita.1",
  soccer_germany_bundesliga: "ger.1",
  soccer_france_ligue_one: "fra.1",
  soccer_uefa_champs_league: "uefa.champions",
  soccer_uefa_nations_league: "uefa.nations",
  soccer_uefa_euro_qualification: "uefa.euroq",
  soccer_fifa_world_cup_qualifiers_europe: "fifa.worldq.uefa",
  soccer_fifa_world_cup_qualifiers_south_america: "fifa.worldq.conmebol",
  soccer_england_league1: "eng.3",
  soccer_england_league2: "eng.4",
  soccer_spain_segunda_division: "esp.2",
  soccer_brazil_campeonato: "bra.1",
};
const LIVE_TTL = 30; // saniye
const OUR_TTL = 300; // bizim maç listemiz daha seyrek değişir
const KICKOFF_TOLERANCE_MS = 20 * 60 * 1000;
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
      body = { guncelleme_utc: new Date().toISOString(), kaynak: "yok", maclar: {} };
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
  const [ours, espn] = await Promise.all([ourMatches(), espnEvents()]);
  const maclar = {};
  for (const m of ours) {
    const g = bestMatch(m, espn[m.lig] || []);
    if (g) maclar[m.mac_id] = { durum: g.state, dakika: g.clock, ev_gol: g.h, dep_gol: g.a };
  }
  return { guncelleme_utc: new Date().toISOString(), kaynak: "espn", maclar };
}

// Bugün ve dün başlayan (ya da yakında başlayacak) maçlarımız: bugun.json + gecmis.json.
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
      if (seen.has(m.mac_id) || !LEAGUES[m.lig] || Math.abs(start - now) > 30 * 3600 * 1000) continue;
      seen.add(m.mac_id);
      out.push({ mac_id: m.mac_id, lig: m.lig, ev: m.ev_sahibi, dep: m.deplasman, start });
    }
  }
  return out;
}

async function espnEvents() {
  const out = {};
  await Promise.all(
    Object.entries(LEAGUES).map(async ([lig, slug]) => {
      try {
        const r = await fetch(`${ESPN}/${slug}/scoreboard`, { cf: { cacheTtl: LIVE_TTL, cacheEverything: true } });
        if (!r.ok) return;
        const data = await r.json();
        out[lig] = (data.events || []).flatMap((ev) => {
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
            clock: st.state === "in" ? (ev.status.displayClock || st.shortDetail || "") : (st.shortDetail || ""),
          }];
        });
      } catch (e) {
        // Bu lig bu turda atlanır.
      }
    }),
  );
  return out;
}

function bestMatch(m, games) {
  let best = null;
  let bestSim = 0;
  for (const g of games) {
    if (Math.abs(g.start - m.start) > KICKOFF_TOLERANCE_MS) continue;
    const sim = (similarity(m.ev, g.home) + similarity(m.dep, g.away)) / 2;
    if (sim > bestSim) [best, bestSim] = [g, sim];
  }
  return bestSim >= MIN_SIMILARITY ? best : null;
}

// Takım adı karşılaştırması (veri hattındaki Python sürümüyle aynı fikir).
const DROP = new Set(["fc", "sk", "fk", "ac", "as", "sc", "cf", "afc", "ssc", "us", "rc", "club", "de", "calcio", "the"]);
function fold(name) {
  return name
    .replace(/ı/g, "i").replace(/İ/g, "I")
    .normalize("NFKD").replace(/[̀-ͯ]/g, "")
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
