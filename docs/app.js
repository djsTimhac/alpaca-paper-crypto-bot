/* Statusseite des Papierkonto-Bots: lädt status.json und rendert sie ohne Abhängigkeiten. */
(() => {
  "use strict";

  const REFRESH_MS = 60000;
  const REPO_URL = "https://github.com/djsTimhac/alpaca-paper-crypto-bot";
  const ACTIONS_URL = `${REPO_URL}/actions`;

  const usdFmt = new Intl.NumberFormat("de-DE", { style: "currency", currency: "USD" });
  const numberFormatters = new Map();
  const dateFmt = new Intl.DateTimeFormat("de-DE", {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    timeZone: "UTC",
  });
  const timeFmt = new Intl.DateTimeFormat("de-DE", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    timeZone: "UTC",
  });

  const SYMBOL_COLORS = {
    "BTC/USD": "#b8791f",
    "ETH/USD": "#3f6a9e",
    "SOL/USD": "#2c8273",
    "LINK/USD": "#7a5ea4",
  };
  const EXTRA_COLORS = ["#8a6c3b", "#5c7c89", "#9a5a6b", "#6f7f4a"];

  const SIGNAL_LABEL = { BUY: "Kaufen", SELL: "Verkaufen", HOLD: "Halten", NO_DATA: "Keine Daten" };
  const SIGNAL_CLASS = { BUY: "badge-buy", SELL: "badge-sell", HOLD: "badge-hold", NO_DATA: "badge-nodata" };
  const ORDER_STATUS = {
    filled: "ausgeführt",
    accepted: "angenommen",
    pending_new: "angenommen",
    new: "offen",
    partially_filled: "teilweise ausgeführt",
    rejected: "abgelehnt",
    canceled: "storniert",
    cancelled: "storniert",
    expired: "abgelaufen",
  };

  const $ = (id) => document.getElementById(id);
  let hadSuccess = false;

  // --- Formatierung (immer UTC, deutsches Zahlenformat) ---------------------
  function fmtNum(value, digits = 2) {
    if (!numberFormatters.has(digits)) {
      numberFormatters.set(
        digits,
        new Intl.NumberFormat("de-DE", { minimumFractionDigits: digits, maximumFractionDigits: digits })
      );
    }
    return numberFormatters.get(digits).format(value);
  }

  function fmtUsd(value) {
    if (value == null || Number.isNaN(Number(value))) return "–";
    return usdFmt.format(Number(value));
  }

  function fmtUsdSigned(value) {
    if (value == null || Number.isNaN(Number(value))) return "–";
    const n = Number(value);
    return `${n > 0 ? "+" : ""}${usdFmt.format(n)}`;
  }

  function fmtUsdPrice(value) {
    if (value == null || Number.isNaN(Number(value))) return "–";
    const n = Number(value);
    if (Math.abs(n) < 1) {
      return `${fmtNum(n, 6)} $`;
    }
    return usdFmt.format(n);
  }

  function fmtPct(fraction, digits = 2) {
    if (fraction == null || Number.isNaN(Number(fraction))) return "–";
    const n = Number(fraction) * 100;
    return `${n > 0 ? "+" : ""}${fmtNum(n, digits)} %`;
  }

  function fmtPctPlain(fraction, digits = 1) {
    if (fraction == null || Number.isNaN(Number(fraction))) return "–";
    return `${fmtNum(Number(fraction) * 100, digits)} %`;
  }

  function fmtQty(value) {
    if (value == null || Number.isNaN(Number(value))) return "–";
    return new Intl.NumberFormat("de-DE", { maximumFractionDigits: 8 }).format(Number(value));
  }

  function parseDate(iso) {
    if (!iso) return null;
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? null : d;
  }

  function fmtTime(iso) {
    const d = parseDate(iso);
    return d ? timeFmt.format(d) : "–";
  }

  function fmtDateTime(iso) {
    const d = parseDate(iso);
    return d ? `${dateFmt.format(d)}, ${timeFmt.format(d)} UTC` : "–";
  }

  function signClass(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n === 0) return "";
    return n > 0 ? "pos" : "neg";
  }

  // --- DOM-Helfer (kein innerHTML mit Daten) --------------------------------
  function h(tag, props, ...children) {
    const node = document.createElement(tag);
    if (props) {
      for (const [key, value] of Object.entries(props)) {
        if (value == null || value === false) continue;
        if (key === "class") node.className = value;
        else if (key === "text") node.textContent = String(value);
        else if (key === "style") node.style.cssText = value;
        else node.setAttribute(key, value === true ? "" : String(value));
      }
    }
    for (const child of children.flat()) {
      if (child == null || child === false) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }

  function colorFor(symbol, index) {
    return SYMBOL_COLORS[symbol] || EXTRA_COLORS[index % EXTRA_COLORS.length];
  }

  // --- Hero: Verteilung Cash vs. Positionen ---------------------------------
  function renderAllocation(positions, account) {
    const bar = $("allocation-bar");
    const legend = $("allocation-legend");
    bar.replaceChildren();
    legend.replaceChildren();

    const cash = Math.max(0, Number(account.cash) || 0);
    const items = positions
      .map((p, index) => ({
        name: p.symbol,
        value: Math.max(0, Number(p.market_value) || 0),
        color: colorFor(p.symbol, index),
      }))
      .filter((item) => item.value > 0);
    const invested = items.reduce((sum, item) => sum + item.value, 0);
    const total = cash + invested;

    bar.setAttribute(
      "aria-label",
      `Verteilung: Cash ${fmtUsd(cash)}, Positionen ${fmtUsd(invested)}`
    );

    if (total <= 0) {
      bar.append(h("span", { class: "seg hatch", style: "flex:1 1 0" }));
      return;
    }

    const addSegment = (className, value, title) => {
      const seg = h("span", { class: `seg ${className}`, title });
      seg.style.flex = `${Math.max(value, 0)} 1 0`;
      bar.append(seg);
      return seg;
    };

    for (const item of items) {
      const fraction = item.value / total;
      const seg = addSegment("", item.value, `${item.name}: ${fmtUsd(item.value)} (${fmtPctPlain(fraction)})`);
      seg.style.background = item.color;
      legend.append(
        h(
          "li",
          null,
          h("span", { class: "swatch", style: `background:${item.color}`, "aria-hidden": "true" }),
          h("b", { text: item.name }),
          fmtUsd(item.value),
          `(${fmtPctPlain(fraction)})`
        )
      );
    }

    addSegment("hatch", cash, `Cash: ${fmtUsd(cash)} (${fmtPctPlain(cash / total)})`);
    legend.append(
      h(
        "li",
        null,
        h("span", { class: "swatch hatch", "aria-hidden": "true" }),
        h("b", { text: "Cash" }),
        fmtUsd(cash),
        `(${fmtPctPlain(cash / total)})`
      )
    );
  }

  // --- Kennzahlen -----------------------------------------------------------
  function renderKpis(doc) {
    const account = doc.account || {};
    const rules = doc.rules || {};
    const pause = doc.pause || {};
    const positions = doc.positions || [];
    const external = positions.some((p) => p.managed === false);
    const items = [
      {
        label: "Cash",
        value: fmtUsd(account.cash),
        note: "frei verfügbar, kein Hebel",
      },
      {
        label: "Kaufkraft",
        value: fmtUsd(account.buying_power),
        note: "laut Alpaca-Papierkonto",
      },
      {
        label: "Offene Positionen",
        value: `${account.positions_count ?? positions.length} / ${rules.max_positions ?? 3}`,
        note: external
          ? "externe Positionen zählen mit"
          : `je Einstieg höchstens ${fmtNum(rules.max_position_pct ?? 10, 0)} % des Kontos`,
      },
      {
        label: "Verlustserie",
        value: `${pause.consecutive_losses ?? 0} in Folge`,
        note: pause.active
          ? `Pause bis ${fmtTime(pause.until)} UTC`
          : `Pause ab ${pause.loss_streak_limit ?? 2} Verlusten · ${pause.duration_hours ?? 4} h`,
      },
    ];
    const wrap = $("kpis");
    wrap.replaceChildren(
      ...items.map((item) =>
        h(
          "div",
          { class: "kpi" },
          h("p", { class: "kpi-label", text: item.label }),
          h("p", { class: "kpi-value", text: item.value }),
          h("p", { class: "kpi-note", text: item.note })
        )
      )
    );
  }

  // --- Banner ---------------------------------------------------------------
  function renderBanners(doc) {
    const wrap = $("banners");
    wrap.replaceChildren();
    const pause = doc.pause || {};
    const rules = doc.rules || {};
    const lastRun = doc.last_run || {};

    if (pause.active) {
      wrap.append(
        h(
          "div",
          { class: "banner banner-warn", role: "status" },
          h("strong", { text: "Handel pausiert." }),
          ` Keine neuen Käufe bis ${fmtDateTime(pause.until)} – ausgelöst durch ${rules.loss_streak_limit ?? 2} Verlusttrades in Folge. Stop-Loss, Trailing-Stop, Gewinnmitnahme und Verkaufssignale laufen weiter.`
        )
      );
    }

    if (lastRun.ok === false) {
      const errors = Array.isArray(lastRun.errors) ? lastRun.errors : [];
      wrap.append(
        h(
          "div",
          { class: "banner banner-bad", role: "alert" },
          h("strong", { text: "Letzter Lauf mit Fehlern." }),
          " Der Bot hat den Lauf nicht sauber abgeschlossen. Details stehen im ",
          h("a", { href: ACTIONS_URL, rel: "noopener" }, "Actions-Protokoll auf GitHub"),
          ".",
          errors.length ? h("ul", null, errors.map((err) => h("li", { text: err }))) : null
        )
      );
    }
  }

  // --- Signale --------------------------------------------------------------
  function renderSignals(signals) {
    const body = $("signals-body");
    body.replaceChildren();
    for (const signal of signals) {
      const spread = signal.spread_pct == null ? null : Number(signal.spread_pct);
      const spreadText =
        spread == null ? "–" : `${spread > 0 ? "+" : ""}${fmtNum(spread, 2)} %`;
      const meta = signal.last_bar_close || signal.last_bar
        ? `4h-Kerze bis ${fmtTime(signal.last_bar_close || signal.last_bar)} UTC`
        : `${signal.bars_used ?? 0} 4h-Kerzen – zu wenig`;
      body.append(
        h(
          "tr",
          null,
          h("td", null, h("span", { class: "symbol", text: signal.symbol })),
          h(
            "td",
            null,
            h("span", {
              class: `badge ${SIGNAL_CLASS[signal.signal] || "badge-hold"}`,
              text: SIGNAL_LABEL[signal.signal] || signal.signal,
            }),
            h("span", { class: "sub", text: meta })
          ),
          h("td", { class: "num", text: fmtUsdPrice(signal.price) }),
          h("td", { class: "num", text: fmtUsdPrice(signal.sma20) }),
          h("td", { class: "num", text: fmtUsdPrice(signal.sma50) }),
          h("td", { class: "num", text: fmtUsdPrice(signal.sma200) }),
          h("td", { class: `num ${signClass(spread)}`, text: spreadText, title: "Abstand SMA 20 zu SMA 50" })
        )
      );
    }
  }

  // --- Positionen -----------------------------------------------------------
  function renderPositions(positions, rules) {
    const body = $("positions-body");
    body.replaceChildren();
    $("positions-count").textContent = `${positions.length} von max. ${rules.max_positions ?? 3}`;
    $("positions-wrap").hidden = positions.length === 0;
    $("positions-empty").hidden = positions.length > 0;

    for (const pos of positions) {
      const external = pos.managed === false;
      const pnlPct = pos.pnl_pct != null ? Number(pos.pnl_pct) : null;
      const pnlClass = signClass(pnlPct);
      const pnlAbs = pos.unrealized_pl == null ? "–" : fmtUsdSigned(pos.unrealized_pl);
      body.append(
        h(
          "tr",
          null,
          h(
            "td",
            null,
            h("span", { class: "symbol", text: pos.symbol }),
            external ? h("span", { class: "tag", text: "extern", title: "Gehört nicht zur Strategie und wird nicht verwaltet" }) : null
          ),
          h("td", { class: "num", text: fmtQty(pos.qty) }),
          h("td", { class: "num", text: fmtUsdPrice(pos.avg_entry_price) }),
          h("td", { class: "num", text: fmtUsdPrice(pos.current_price) }),
          h("td", { class: "num", text: fmtUsd(pos.market_value) }),
          h("td", {
            class: "num",
            text: external || pos.stop_loss_price == null ? "–" : fmtUsdPrice(pos.stop_loss_price),
            title: `Stop-Loss: ${fmtNum(rules.stop_loss_pct ?? 8, 0)} % unter dem Einstieg, danach Trailing-Stop ${fmtNum(rules.trailing_stop_pct ?? 8, 0)} % unter dem höchsten Hoch seit Einstieg`,
          }),
          h("td", {
            class: "num",
            text: external || pos.take_profit_price == null ? "–" : fmtUsdPrice(pos.take_profit_price),
            title: `Gewinnmitnahme: ${fmtNum(rules.take_profit_pct ?? 25, 0)} % über dem Einstieg`,
          }),
          h(
            "td",
            { class: `num ${pnlClass}` },
            pnlAbs,
            h("span", { class: "sub", text: fmtPct(pnlPct) })
          )
        )
      );
    }
  }

  // --- Orders in diesem Lauf ------------------------------------------------
  function renderOrdersRun(orders) {
    const wrap = $("orders-run-wrap");
    const body = $("orders-run-body");
    const empty = $("orders-run-empty");
    wrap.hidden = orders.length === 0;
    empty.hidden = orders.length > 0;
    body.replaceChildren();

    for (const order of orders) {
      const isBuy = order.side === "buy";
      const statusLabel = ORDER_STATUS[order.status] || order.status || "–";
      const badStatus = ["rejected", "canceled", "cancelled", "expired"].includes(order.status);
      const statusClass = order.status === "filled" ? "pos" : badStatus ? "neg" : "";
      const titleParts = [`Alpaca-Status: ${order.status || "–"}`];
      if (order.estimated_notional_usd != null) {
        titleParts.push(`Geschätztes Volumen: ${fmtUsd(order.estimated_notional_usd)}`);
      }
      body.append(
        h(
          "tr",
          null,
          h("td", { class: "num", text: `${fmtTime(order.time)} UTC` }),
          h("td", null, h("span", { class: "symbol", text: order.symbol })),
          h("td", { class: `num ${isBuy ? "pos" : "neg"}`, text: isBuy ? "Kauf" : "Verkauf" }),
          h("td", { class: "num", text: fmtQty(order.qty) }),
          h("td", { text: order.reason || "–" }),
          h("td", { class: `num ${statusClass}`, text: statusLabel, title: titleParts.join(" · ") }),
          h("td", {
            class: "num",
            text: order.filled_avg_price != null ? fmtUsdPrice(order.filled_avg_price) : "–",
            title: `Geschätztes Volumen: ${order.estimated_notional_usd != null ? fmtUsd(order.estimated_notional_usd) : "–"}`,
          })
        )
      );
    }
  }

  // --- Offene Orders --------------------------------------------------------
  function renderOpenOrders(orders) {
    const wrap = $("open-orders-wrap");
    const body = $("open-orders-body");
    const empty = $("open-orders-empty");
    $("open-orders-count").textContent = String(orders.length);
    wrap.hidden = orders.length === 0;
    empty.hidden = orders.length > 0;
    body.replaceChildren();

    for (const order of orders) {
      const amount =
        order.qty != null ? fmtQty(order.qty) : order.notional != null ? fmtUsd(order.notional) : "–";
      body.append(
        h(
          "tr",
          null,
          h("td", null, h("span", { class: "symbol", text: order.symbol })),
          h("td", { text: order.side === "buy" ? "Kauf" : order.side === "sell" ? "Verkauf" : order.side || "–" }),
          h("td", { text: order.type || "–" }),
          h("td", { class: "num", text: amount }),
          h("td", { class: "num", text: order.limit_price != null ? fmtUsdPrice(order.limit_price) : "–" }),
          h("td", { class: "num", text: order.stop_price != null ? fmtUsdPrice(order.stop_price) : "–" }),
          h("td", { text: order.status || "–" }),
          h("td", { class: "num", text: fmtDateTime(order.submitted_at) })
        )
      );
    }
  }

  // --- Letzte Trades --------------------------------------------------------
  function renderTrades(trades) {
    const wrap = $("trades-wrap");
    const body = $("trades-body");
    const empty = $("trades-empty");
    wrap.hidden = trades.length === 0;
    empty.hidden = trades.length > 0;
    body.replaceChildren();

    for (const trade of trades) {
      const cls = signClass(trade.realized_pl);
      body.append(
        h(
          "tr",
          null,
          h("td", { class: "num", text: fmtDateTime(trade.exit_time) }),
          h("td", null, h("span", { class: "symbol", text: trade.symbol })),
          h("td", { class: `num ${cls}`, text: fmtUsdSigned(trade.realized_pl) }),
          h("td", { class: `num ${cls}`, text: fmtPct(trade.pnl_pct) }),
          h("td", { class: "num", text: fmtQty(trade.qty) }),
          h("td", {
            class: "num",
            text: `${fmtUsdPrice(trade.entry_price)} → ${fmtUsdPrice(trade.exit_price)}`,
            title: `Kauf ${fmtDateTime(trade.entry_time)} · Verkauf ${fmtDateTime(trade.exit_time)}`,
          })
        )
      );
    }
  }

  // --- Gesamtansicht --------------------------------------------------------
  function render(doc) {
    hadSuccess = true;
    $("loading").hidden = true;
    $("content").hidden = false;

    const account = doc.account || {};
    const positions = doc.positions || [];

    $("updated").textContent = `Stand: ${fmtDateTime(doc.generated_at)} · Aktualisierung alle 60 s`;
    $("equity-value").textContent = fmtUsd(account.equity);

    const invested = positions.reduce((sum, pos) => sum + (Number(pos.market_value) || 0), 0);
    $("equity-sub").textContent = `Cash ${fmtUsd(account.cash)} · in Positionen ${fmtUsd(invested)} · Kaufkraft ${fmtUsd(account.buying_power)}`;

    const chips = $("chips");
    chips.replaceChildren();
    const pause = doc.pause || {};
    const lastRun = doc.last_run || {};
    chips.append(
      pause.active
        ? h("span", { class: "chip is-warn", text: `Pausiert bis ${fmtTime(pause.until)} UTC` })
        : h("span", { class: "chip is-ok", text: "Handel aktiv" })
    );
    chips.append(
      lastRun.ok === false
        ? h("span", { class: "chip is-bad", text: `Letzter Lauf mit Fehlern · ${fmtTime(lastRun.at)} UTC` })
        : h("span", { class: "chip is-ok", text: `Letzter Lauf ok · ${fmtTime(lastRun.at)} UTC` })
    );
    if (lastRun.orders_placed != null) {
      const count = Number(lastRun.orders_placed);
      chips.append(
        h("span", {
          class: "chip",
          text: count === 1 ? "1 Order im letzten Lauf" : `${count} Orders im letzten Lauf`,
        })
      );
    }

    renderAllocation(positions, account);
    renderKpis(doc);
    renderBanners(doc);
    renderSignals(doc.signals || []);
    renderPositions(positions, doc.rules || {});
    renderOrdersRun(doc.orders_this_run || []);
    renderOpenOrders(doc.open_orders || []);
    renderTrades(doc.recent_trades || []);
  }

  // --- Laden und Aktualisieren ---------------------------------------------
  async function load() {
    try {
      const response = await fetch(`status.json?t=${Date.now()}`, { cache: "no-store" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const doc = await response.json();
      render(doc);
      $("refresh-warning").hidden = true;
    } catch (error) {
      if (hadSuccess) {
        const warn = $("refresh-warning");
        warn.textContent = `Aktualisierung fehlgeschlagen (${error.message}). Angezeigt wird der zuletzt geladene Stand.`;
        warn.hidden = false;
      } else {
        $("loading").hidden = false;
        $("loading").textContent =
          `Status konnte nicht geladen werden (${error.message}). Bitte die Actions-Läufe auf GitHub prüfen.`;
        $("updated").textContent = "Status nicht verfügbar";
      }
    }
  }

  load();
  setInterval(() => {
    if (!document.hidden) load();
  }, REFRESH_MS);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) load();
  });
})();
