/* The direct-trading page, wired to the engine over pywebview's JS bridge.
 *
 * The ticket's rules are the design's, which are the book's: the side falls out of where
 * the stop sits (below price/entry = buy, above = sell), rr and target sync with
 * whichever was touched last keeping its meaning, and there is no lots field — every
 * slave sizes from its own risk budget, so the ticket shows what each would risk instead.
 * The book still rules on every order; this page's checks only keep the button honest.
 */
'use strict';

var $ = function (id) { return document.getElementById(id); };

// --- state ---------------------------------------------------------------------------------
var S = {
  symbol: '', type: 'market', tf: 'M5',
  lastTouched: 'rr',
  live: null,          // last state() answer from the engine
  candles: [],         // last rates() answer, oldest first
  candlesKey: '',      // symbol|tf the candles belong to
  digits: 2,           // decimals for formatting prices: the feed's own, or seen in the data
  meta: null,          // the feed's pricing facts for the charted symbol, from rates()
  metaSymbol: '',      // the symbol S.meta belongs to; stale meta must never price another
  priceFmtKey: '',     // the precision|minMove the chart's axis was last told to print
  dragging: null,      // 'sl' | 'tp' | 'entry' while a line is held, whichever mode owns it
  sideHeld: null,      // the market ticket's side, decided when the stop last changed
  sideStop: '',        // the stop field's text the held side was decided for
  crossedSince: 0,     // when the price first sat past the held stop; 0 while it does not
  notice: '', noticeTone: '',
  mode: 'new',         // 'new' places orders; 'modify' takes the panel AND the chart for one trade
  modRow: null,        // the trade being modified, as its book row read at entry
  placing: false,
  placedUntil: 0,      // while now < this, the place button says "✓ Placed" and stays dead
  haltBusy: false,
  guardSeen: null,     // guard-event keys already toasted; null until the first poll primes it
  problemSeen: null,   // plain-failure keys already toasted, primed the same way
  page: 'trading',     // which page owns #main: 'trading' or 'terminals'
  openCopies: {},      // book tickets whose copies are unfolded beneath their row
  watch: [],           // the watch strip's symbols, in the order they were starred
  memo: {}             // per-symbol ticket memory: the levels typed, waiting to come back
};

var WATCH_CAP = 8;     // chips on the strip; each one rides every feed snapshot and warm
var MEMO_TTL_MS = 24 * 3600 * 1000; // levels planned on yesterday's prices are a trap

var defaultRr = '';
try {
  S.symbol = localStorage.getItem('dt-symbol') || '';
  S.tf = localStorage.getItem('dt-tf') || 'M5';
  defaultRr = localStorage.getItem('dt-rr') || '';
  var savedPage = localStorage.getItem('dt-page');
  if (['terminals', 'guards', 'news', 'history', 'settings'].indexOf(savedPage) >= 0) S.page = savedPage;
  var rawWatch = localStorage.getItem('dt-watch') || '';
  S.watch = rawWatch ? rawWatch.split(',').filter(function (s) { return s; }) : [];
  var rawMemo = JSON.parse(localStorage.getItem('dt-memo') || '{}');
  var memoCutoff = Date.now() - MEMO_TTL_MS;
  Object.keys(rawMemo).forEach(function (k) {
    if (rawMemo[k] && rawMemo[k].at > memoCutoff) S.memo[k] = rawMemo[k];
  });
} catch (e) { /* storage may be unavailable; defaults are fine */ }

function saveWatch() {
  try { localStorage.setItem('dt-watch', S.watch.join(',')); } catch (e) { /* fine */ }
}

function saveMemos() {
  try { localStorage.setItem('dt-memo', JSON.stringify(S.memo)); } catch (e) { /* fine */ }
}

function rememberRr(text) {
  // The last rr that meant something becomes the default, restarts included.
  var v = parseFloat(text);
  if (!isFinite(v) || v <= 0) return;
  defaultRr = text;
  try { localStorage.setItem('dt-rr', text); } catch (e) { /* fine */ }
}

function num(text) { var v = parseFloat(text); return isFinite(v) ? v : NaN; }

function fmt(price) {
  return (Math.round(price * Math.pow(10, S.digits)) / Math.pow(10, S.digits)).toFixed(S.digits);
}

function decimalsOf(x) {
  var s = String(x);
  var i = s.indexOf('.');
  return i < 0 ? 0 : Math.min(8, s.length - i - 1);
}

function symbolMeta() {
  // The feed's pricing facts, but only while they are the charted symbol's own.
  return S.meta && S.metaSymbol === S.symbol ? S.meta : null;
}

function pipSize() {
  // The quoting convention's pip: the point on most symbols, ten points where the broker
  // quotes an extra fractional digit (5-digit FX, 3-digit JPY pairs).
  var m = symbolMeta();
  if (!m || !(m.point > 0)) return 0;
  return m.digits === 3 || m.digits === 5 ? m.point * 10 : m.point;
}

function pips(dist) {
  var p = pipSize();
  if (!(p > 0)) return null;
  var v = dist / p;
  return (v >= 100 ? Math.round(v) : Math.round(v * 10) / 10) + ' pips';
}

function distText(dist) {
  // A distance said the way a trader thinks in: pips when the feed has given the symbol's
  // point, the formatted price delta until then.
  return pips(dist) || fmt(dist);
}

// --- the chart -----------------------------------------------------------------------------
var chart = null, series = null, lineSl = null, lineTp = null, lineEntry = null;

function activeFieldIds() {
  // The chart always drags the fields of whichever panel owns it: the ticket's in new
  // mode, the modify form's in modify mode. One chart, one job at a time.
  if (S.mode === 'modify') {
    var ids = { sl: 'm-sl', tp: 'm-tp' };
    if (S.modRow && !S.modRow.open) ids.entry = 'm-entry';
    return ids;
  }
  var ids2 = { sl: 'f-stop', tp: 'f-tp' };
  if (S.type !== 'market') ids2.entry = 'f-entry';
  return ids2;
}

function makeChart() {
  var el = $('chart');
  chart = LightweightCharts.createChart(el, {
    layout: {
      background: { type: 'solid', color: '#221d16' },
      textColor: '#a39a87',
      fontFamily: "'JetBrains Mono', Consolas, monospace",
      fontSize: 12
    },
    grid: {
      vertLines: { color: '#2c2720' },
      horzLines: { color: '#2c2720' }
    },
    rightPriceScale: { borderColor: '#332d23' },
    timeScale: { borderColor: '#332d23', timeVisible: true, secondsVisible: false },
    crosshair: {
      horzLine: { color: '#a39a87', labelBackgroundColor: '#4a4235' },
      vertLine: { color: '#a39a87', labelBackgroundColor: '#4a4235' }
    }
  });
  series = chart.addCandlestickSeries({
    upColor: '#7fbf6e', downColor: '#e5645a',
    wickUpColor: '#7fbf6e', wickDownColor: '#e5645a',
    borderVisible: false
  });
  new ResizeObserver(function () {
    var r = el.getBoundingClientRect();
    chart.resize(Math.floor(r.width), Math.floor(r.height));
  }).observe(el);

  // Dragging the levels: grab the nearest line within reach, write the price it is let
  // go at straight into the ticket's field — the field is what actually moves.
  function nearestLine(y) {
    var ids = activeFieldIds();
    var best = null, bestAway = 9;
    Object.keys(ids).forEach(function (which) {
      var price = num($(ids[which]).value);
      if (!isFinite(price) || price <= 0) return;
      var at = series.priceToCoordinate(price);
      if (at === null) return;
      var away = Math.abs(at - y);
      if (away < bestAway) { bestAway = away; best = which; }
    });
    return best;
  }
  el.addEventListener('mousedown', function (ev) {
    if (!S.candles.length || ev.button !== 0) return;
    var y = ev.clientY - el.getBoundingClientRect().top;
    var best = nearestLine(y);
    if (best === null) {
      // A click with no stop yet starts the ticket: the stop lands where the click is,
      // and the side falls out of it as always. Only the ticket seeds this way.
      var stopBox = $('f-stop');
      if (S.mode === 'new' && !stopBox.value.trim()) {
        var price = series.coordinateToPrice(y);
        if (price !== null) { stopBox.value = fmt(price); onLevelTyped('sl'); }
      }
      return;
    }
    S.dragging = best;
    el.classList.add('dragging');
    chart.applyOptions({ handleScroll: false, handleScale: false });
    ev.preventDefault();
  });
  // A line within grab reach shows its cursor, so it reads as draggable before it is.
  el.addEventListener('mousemove', function (ev) {
    if (S.dragging || !S.candles.length) return;
    var y = ev.clientY - el.getBoundingClientRect().top;
    el.classList.toggle('line-hover', nearestLine(y) !== null);
  });
  el.addEventListener('mouseleave', function () { el.classList.remove('line-hover'); });
  window.addEventListener('mousemove', function (ev) {
    if (!S.dragging) return;
    var y = ev.clientY - el.getBoundingClientRect().top;
    var price = series.coordinateToPrice(y);
    if (price === null) return;
    $(activeFieldIds()[S.dragging]).value = fmt(price);
    if (S.mode === 'modify') renderModify();
    else onLevelTyped(S.dragging);
  });
  window.addEventListener('mouseup', function () {
    if (!S.dragging) return;
    S.dragging = null;
    el.classList.remove('dragging');
    chart.applyOptions({ handleScroll: true, handleScale: true });
  });
}

function setLine(which, price, opts) {
  var have = which === 'sl' ? lineSl : which === 'tp' ? lineTp : lineEntry;
  if (have) { series.removePriceLine(have); have = null; }
  if (price && isFinite(price)) {
    have = series.createPriceLine(Object.assign({ price: price, lineWidth: 2, axisLabelVisible: true }, opts));
  }
  if (which === 'sl') lineSl = have; else if (which === 'tp') lineTp = have; else lineEntry = have;
}

function showCandles(data) {
  var key = S.symbol + '|' + S.tf;
  var moved = key !== S.candlesKey;
  var fresh = moved || data.length !== S.candles.length ||
    (data.length && S.candles.length && data[data.length - 1].time !== S.candles[S.candles.length - 1].time);
  S.candles = data;
  if (!data.length) {
    // The key stays unset, so the first real bars count as a move and reset the scales.
    S.candlesKey = '';
    series.setData([]);
    return;
  }
  S.candlesKey = key;
  var m = symbolMeta();
  if (m && m.digits > 0) {
    S.digits = m.digits;
  } else {
    var d = 0;
    for (var i = Math.max(0, data.length - 20); i < data.length; i++) d = Math.max(d, decimalsOf(data[i].close));
    S.digits = Math.max(d, 1);
  }
  // The axis must print the symbol's own precision: the series' default is 2 decimals,
  // which collapsed every EURUSD label to "1.10" while XAUUSD happened to fit.
  var fmtKey = S.digits + '|' + (m && m.point > 0 ? m.point : 0);
  if (fmtKey !== S.priceFmtKey) {
    S.priceFmtKey = fmtKey;
    series.applyOptions({
      priceFormat: {
        type: 'price',
        precision: S.digits,
        minMove: m && m.point > 0 ? m.point : Math.pow(10, -S.digits)
      }
    });
  }
  if (fresh) series.setData(data);
  else series.update(data[data.length - 1]);
  if (moved) {
    // A new symbol or timeframe is a new chart, and whatever zoom or axis drag was done
    // on the old one must not carry over. Dragging the price axis turns autoscale off
    // FOR GOOD in lightweight-charts -- that is how ETH's bars ended up invisible under
    // BTC's left-over 61k-69k range -- so it is switched back on here explicitly.
    chart.priceScale('right').applyOptions({ autoScale: true });
    chart.timeScale().fitContent();
  }
}

// --- modify mode: the panel and the chart belong to one trade ------------------------------
function enterModify(row) {
  S.mode = 'modify';
  S.modRow = row;
  if (row.symbol !== S.symbol) {
    // The chart follows the trade: modifying is meaningless over another symbol's bars.
    S.symbol = row.symbol;
    $('f-symbol').value = row.symbol;
    symbolChanged(); // the ticket's levels were the old symbol's; they come back blank
    $('chart-title').firstChild.textContent = row.symbol + ' ';
    pollRates();
  }
  $('m-entry').value = row.open ? '' : px(row.entry);
  $('m-sl').value = row.sl ? px(row.sl) : '';
  $('m-tp').value = row.tp ? px(row.tp) : '';
  $('mod-notice').textContent = '';
  $('mod-notice').className = 'notice';
  $('ticket').hidden = true;
  $('modify-panel').hidden = false;
  $('chart-hint').textContent = 'drag the lines — nothing changes until Apply';
  renderModify();
  $('m-sl').focus();
}

function exitModify() {
  S.mode = 'new';
  S.modRow = null;
  $('modify-panel').hidden = true;
  $('ticket').hidden = false;
  $('chart-hint').textContent = 'drag the SL / TP lines · click with no stop to set one';
  renderTicket();
}

function renderModify() {
  var row = S.modRow;
  if (!row) return;
  var q = S.live && S.live.quote;
  $('mod-title').textContent = 'Modify #' + row.ticket + ' · ' + row.symbol;
  $('mod-quote').textContent = q ? 'bid ' + q.bid + ' · ask ' + q.ask : '';

  var facts = $('mod-facts');
  facts.textContent = '';
  var side = document.createElement('span');
  side.className = row.side === 'buy' ? 'side-buy' : 'side-sell';
  side.textContent = row.side + (row.kind === 'market' ? '' : ' ' + row.kind);
  facts.appendChild(side);
  var lots = document.createElement('span');
  lots.textContent = row.lots + ' lots';
  facts.appendChild(lots);
  var at = document.createElement('span');
  at.textContent = (row.open ? 'in at ' : 'resting at ') + px(row.entry);
  facts.appendChild(at);
  if (row.open && row.copies && row.copies.length) {
    var cp = copiesSummary(row);
    var cps = document.createElement('span');
    cps.className = cp.cls;
    cps.textContent = 'copies: ' + cp.text;
    cps.dataset.tip = cp.title;
    facts.appendChild(cps);
  }

  $('mod-entry-field').hidden = row.open;

  var way = row.side === 'buy' ? 1 : -1;
  var entry = row.open ? row.entry : num($('m-entry').value);
  var sl = num($('m-sl').value), tp = num($('m-tp').value);
  var entryOk = isFinite(entry) && entry > 0;
  var slOk = isFinite(sl) && sl > 0;
  var tpIn = isFinite(tp) && tp > 0;

  var slDelta = $('m-sl-delta');
  if (slOk && entryOk) {
    var risk = way * (entry - sl);
    if (risk > 0) {
      slDelta.textContent = '−' + distText(risk) + ' from the entry';
      slDelta.className = 'field-note red';
    } else if (risk === 0) {
      slDelta.textContent = 'at the entry — breakeven';
      slDelta.className = 'field-note blue';
    } else {
      slDelta.textContent = '+' + distText(-risk) + ' past the entry — profit locked';
      slDelta.className = 'field-note blue';
    }
  } else {
    slDelta.textContent = '';
    slDelta.className = 'field-note';
  }
  $('m-tp-delta').textContent = tpIn && entryOk
    ? (way * (tp - entry) >= 0 ? '+' : '−') + distText(Math.abs(tp - entry))
    : '';
  if (!row.open && entryOk && q) {
    var away = entry - (row.side === 'buy' ? q.ask : q.bid);
    $('m-entry-delta').textContent = (away >= 0 ? '+' : '−') + distText(Math.abs(away)) + ' from price';
  } else {
    $('m-entry-delta').textContent = '';
  }

  var apply = $('mod-apply');
  apply.textContent = 'Apply to #' + row.ticket;
  apply.disabled = !slOk || (!row.open && !entryOk);

  // The chart carries only this trade, as a draft: dashed until Apply makes it real.
  setLine('entry', entryOk ? entry : NaN, row.open
    ? { color: '#6f6757', lineWidth: 1, lineStyle: LightweightCharts.LineStyle.Dotted, title: 'entry' }
    : { color: '#7ea6e0', lineStyle: LightweightCharts.LineStyle.Dashed, title: 'entry' });
  setLine('sl', slOk ? sl : NaN, {
    color: '#e5645a', lineStyle: LightweightCharts.LineStyle.Dashed, title: '#' + row.ticket + ' SL'
  });
  setLine('tp', tpIn ? tp : NaN, {
    color: '#7fbf6e', lineStyle: LightweightCharts.LineStyle.Dashed, title: '#' + row.ticket + ' TP'
  });
}

function applyModify() {
  var row = S.modRow;
  if (!row) return;
  function bad(msg) {
    var n = $('mod-notice');
    n.textContent = msg;
    n.className = 'notice bad';
  }
  var sl = num($('m-sl').value), tp = num($('m-tp').value);
  if (!isFinite(sl) || sl <= 0) { bad('The stop loss is required.'); return; }
  var call;
  if (row.open) {
    call = api().modify_position(row.ticket, sl, isFinite(tp) && tp > 0 ? tp : 0);
  } else {
    var entry = num($('m-entry').value);
    if (!isFinite(entry) || entry <= 0) { bad('The entry price is required.'); return; }
    call = api().modify_order(row.ticket, entry, sl, isFinite(tp) && tp > 0 ? tp : 0);
  }
  call.then(function (r) {
    if (r.ok) { toast(r.message, 'ok'); exitModify(); poll(); }
    else bad(r.message);
  });
}

function nudgeLastBar(bid) {
  // Between bar refreshes the last candle moves live off the quote, like the TUI's chart.
  // Only once the bars on the chart are this symbol's own: right after a symbol change
  // the old symbol's candles are still up while the feed warms, and nudging those with
  // the new quote smears one symbol's price into another's bar and wrecks the scale.
  if (S.candlesKey !== S.symbol + '|' + S.tf) return;
  if (!S.candles.length || !isFinite(bid)) return;
  var last = S.candles[S.candles.length - 1];
  if (bid === last.close) return;
  last = {
    time: last.time, open: last.open,
    high: Math.max(last.high, bid), low: Math.min(last.low, bid), close: bid
  };
  S.candles[S.candles.length - 1] = last;
  series.update(last);
}

// --- the ticket's arithmetic ---------------------------------------------------------------
function compute() {
  var q = S.live && S.live.quote;
  var isPending = S.type !== 'market';
  var stop = num($('f-stop').value);
  var stopIn = isFinite(stop) && stop > 0;
  var entryIn = num($('f-entry').value);

  var side = null, entry = NaN, crossed = false;
  if (stopIn) {
    if (isPending) {
      if (isFinite(entryIn) && entryIn > 0) {
        if (stop < entryIn) side = 'buy';
        else if (stop > entryIn) side = 'sell';
        entry = entryIn;
      }
    } else if (q) {
      // The side falls out of the stop — but only when the stop is the person's own
      // move. Re-deciding it on every tick made a stop parked near the price flip the
      // whole ticket buy / sell / no-side at poll rate (the flicker-as-if-hanging bug:
      // drag the stop across the entry, leave it by the price, and the breathing quote
      // repaints the intent every 600 ms). So the side is decided when the stop text
      // changes and held while it stands still; a market that then walks across the
      // held stop is said in the notice, never by flipping the ticket.
      var raw = stop < q.bid ? 'buy' : stop > q.ask ? 'sell' : null;
      var stopNow = $('f-stop').value;
      if (raw !== null && (S.sideStop !== stopNow || !S.sideHeld)) {
        S.sideHeld = raw;
        S.sideStop = stopNow;
      }
      side = S.sideStop === stopNow ? S.sideHeld : raw;
      if (side === 'buy') entry = q.ask;
      else if (side === 'sell') entry = q.bid;
      // "The price crossed the stop" is itself a tick-by-tick fact, so said raw it
      // would flap exactly like the side used to. It only counts once it has held
      // for a moment; the all-clear is instant.
      var rawCrossed = side === 'buy' ? stop >= q.bid : side === 'sell' ? stop <= q.ask : false;
      if (!rawCrossed) S.crossedSince = 0;
      else if (!S.crossedSince) S.crossedSince = Date.now();
      crossed = !!S.crossedSince && Date.now() - S.crossedSince > 1500;
    }
  }
  var entryOk = isFinite(entry) && entry > 0 && side !== null;
  var dist = entryOk ? Math.abs(entry - stop) : 0;

  var rrIn = num($('f-rr').value), tpIn = num($('f-tp').value);
  var rr = NaN, tp = NaN;
  if (S.lastTouched === 'tp' && isFinite(tpIn) && tpIn > 0) {
    tp = tpIn;
    if (dist > 0) rr = Math.abs(tp - entry) / dist;
  } else if (isFinite(rrIn) && rrIn > 0) {
    rr = rrIn;
    if (entryOk) tp = side === 'buy' ? entry + dist * rr : entry - dist * rr;
  }
  var tpOk = entryOk && isFinite(tp) && (side === 'buy' ? tp > entry : tp < entry);
  var ok = entryOk && tpOk && isFinite(rr) && rr > 0 && !crossed;

  var halted = S.live && !S.live.copying;
  var problem = '';
  if (!S.live) problem = 'Starting…';
  else if (!S.live.direct) problem = 'This profile copies a master — switch it to direct trading on the Settings page first.';
  else if (halted) problem = 'Copying is halted. Resume to place orders.';
  else if (!S.symbol) problem = 'Name the symbol to trade.';
  else if (!q) problem = S.live.feed ? 'Waiting for ' + S.live.feed + ' to quote ' + S.symbol + '…'
    : 'No feed: connect an MT5 slave to quote prices.';
  else if (!stopIn) problem = 'Set a stop loss — the side and every slave’s size come from it.';
  else if (isPending && !(isFinite(entryIn) && entryIn > 0)) problem = 'Enter an entry price.';
  else if (isPending && parseExpiry($('f-expiry').value) === null) problem = 'The expiry did not read — use minutes, 45m, 2h or eod; blank rests it until cancelled.';
  else if (side === null) problem = isPending ? 'Stop equals the entry — move one of them.'
    : 'The stop sits inside the spread — nudge it to pick a side.';
  else if (crossed) problem = 'The price has walked across the stop — move the stop; the side only changes when you do.';
  else if (!isFinite(rr) || rr <= 0) problem = 'Enter a risk : reward or a take profit.';
  else if (!tpOk) problem = side === 'buy' ? 'Take profit must be above the entry for a buy.'
    : 'Take profit must be below the entry for a sell.';

  return {
    isPending: isPending, side: side, entry: entry, entryOk: entryOk, crossed: crossed,
    dist: dist, rr: rr, tp: tp, ok: ok, problem: problem, halted: !!halted, stopIn: stopIn
  };
}

function renderTicket() {
  if (S.mode === 'modify') {
    renderModify();
    return null;
  }
  var t = compute();
  var q = S.live && S.live.quote;

  var m = symbolMeta();
  var qf = function (v) { return m && m.digits > 0 ? v.toFixed(m.digits) : String(v); };
  $('quote-line').textContent = q ? 'bid ' + qf(q.bid) + ' · ask ' + qf(q.ask) : '';

  var note = $('side-note');
  if (t.crossed) {
    // The held side's geometry claim would be a lie right now; the notice says why.
    note.textContent = '';
    note.className = 'field-note';
  } else if (t.stopIn && t.side === 'buy') {
    note.textContent = 'stop below the ' + (t.isPending ? 'entry' : 'price') + ' → buying';
    note.className = 'field-note blue';
  } else if (t.stopIn && t.side === 'sell') {
    note.textContent = 'stop above the ' + (t.isPending ? 'entry' : 'price') + ' → selling';
    note.className = 'field-note red';
  } else {
    note.textContent = '';
    note.className = 'field-note';
  }

  $('stop-delta').textContent = t.ok ? '−' + distText(t.dist) : '';
  $('target-delta').textContent = t.ok ? '+' + distText(Math.abs(t.tp - t.entry)) : '';

  // The field not touched last follows the one that was.
  if (S.lastTouched === 'rr') {
    var tpBox = $('f-tp');
    if (document.activeElement !== tpBox) tpBox.value = t.ok ? fmt(t.tp) : tpBox.value;
  } else {
    var rrBox = $('f-rr');
    if (document.activeElement !== rrBox && t.ok) {
      rrBox.value = String(Math.round(t.rr * 100) / 100);
    }
  }

  // Slaves size themselves from their own risk: a row per slave, name left, lots right.
  var block = $('sizing-block');
  var rowsEl = $('sizing-rows');
  var sizing = (S.live && S.live.sizing) || [];
  var restingN = (S.live && S.live.sizingResting) || 0;
  if (S.live && S.live.direct && !sizing.length) {
    block.hidden = false;
    rowsEl.textContent = '';
    $('sizing-sub').textContent = '';
    $('sizing-note').textContent = restingN
      ? 'Every slave is in a resting bin — nothing will take this order.'
      : 'No enabled slaves — nothing will be copied.';
  } else if (t.ok && sizing.length) {
    block.hidden = false;
    $('sizing-sub').textContent = 'each from its own risk per trade';
    rowsEl.textContent = '';
    sizing.forEach(function (s) {
      var row = document.createElement('div');
      row.className = 'sizing-row';
      var name = document.createElement('span');
      name.className = 'name';
      name.textContent = s.name;
      var lots = document.createElement('span');
      var vpu = m ? m.valuePerUnit : 0;
      if (s.budget === null || !t.dist) {
        lots.className = 'lots unknown';
        lots.textContent = s.risk + ' · balance unknown';
      } else if (!(vpu > 0)) {
        // Without the feed's tick value, budget / distance is off by the contract size —
        // the 1,249,718-lots bug. Better no number than that one.
        lots.className = 'lots unknown';
        lots.textContent = s.risk + ' · sized at the terminal';
      } else {
        lots.className = 'lots';
        lots.textContent = '≈' + Math.max(0.01, s.budget / (t.dist * vpu)).toFixed(2) + ' lots';
      }
      row.appendChild(name);
      row.appendChild(lots);
      rowsEl.appendChild(row);
    });
    $('sizing-note').textContent =
      (restingN ? restingN + ' resting slave' + (restingN === 1 ? '' : 's')
        + ' will not take this order · ' : '')
      + '≈ estimated — each terminal prices the stop and adds its commission';
  } else {
    block.hidden = true;
  }

  // The button narrates the act: Placing… while the engine rules, ✓ Placed while the
  // order is fresh — dead both times, so an impatient second click cannot double an order.
  var place = $('place-btn');
  var typeWord = t.isPending ? ' ' + S.type : '';
  if (S.placing) {
    place.textContent = 'Placing…';
    place.disabled = true;
    place.className = t.side || '';
  } else if (Date.now() < S.placedUntil) {
    place.textContent = '✓ Placed';
    place.disabled = true;
    place.className = 'placed';
  } else {
    place.textContent = t.side
      ? (t.side === 'buy' ? 'Buy' : 'Sell') + typeWord + ' ' + S.symbol
      : 'Set the levels first';
    place.disabled = t.problem !== '';
    place.className = t.problem === '' ? t.side : '';
  }

  var noticeEl = $('notice');
  if (t.problem && S.live && S.live.direct) {
    noticeEl.textContent = t.problem;
    noticeEl.className = 'notice warn';
  } else if (!S.live || S.live.direct) {
    noticeEl.textContent = S.notice;
    noticeEl.className = 'notice ' + S.noticeTone;
  } else {
    noticeEl.textContent = t.problem;
    noticeEl.className = 'notice warn';
  }

  // The chart carries the same levels.
  setLine('entry', t.entryOk ? t.entry : (t.isPending ? num($('f-entry').value) : NaN), {
    color: '#7ea6e0', lineStyle: LightweightCharts.LineStyle.Dotted,
    title: t.side ? (t.side === 'buy' ? 'buy' : 'sell') : 'entry'
  });
  var slv = num($('f-stop').value);
  setLine('sl', isFinite(slv) && slv > 0 ? slv : NaN, {
    color: '#e5645a', lineStyle: LightweightCharts.LineStyle.Dashed, title: 'SL'
  });
  // The TP line follows the field, valid or not: dragging the stop across the price flips
  // the side and may make the target momentarily wrong, but a vanishing line reads as a
  // bug — the notice already says what is wrong, so the line stays put to be dragged.
  var tpLine = S.lastTouched === 'tp' ? num($('f-tp').value) : (isFinite(t.tp) ? t.tp : num($('f-tp').value));
  setLine('tp', isFinite(tpLine) && tpLine > 0 ? tpLine : NaN, {
    color: '#7fbf6e', lineStyle: LightweightCharts.LineStyle.Dashed, title: 'TP'
  });

  return t;
}

// --- shell chrome --------------------------------------------------------------------------
function renderShell() {
  var live = S.live;
  if (!live) return;
  $('profile-name').textContent = live.profile;
  var pill = $('live-pill');
  pill.className = 'live-pill' + (live.copying ? '' : ' halted');
  $('live-label').textContent = live.copying ? (live.dryRun ? 'LIVE · DRY' : 'LIVE') : 'HALTED';
  var halt = $('halt-btn');
  halt.textContent = live.copying ? 'Halt all' : 'Resume copying';
  halt.className = 'halt-btn' + (live.copying ? '' : ' resume');
  halt.disabled = S.haltBusy;

  $('page-sub').textContent = live.direct
    ? 'Orders placed here are copied to ' + slaveCount(live.receiving, live.slaves)
    : 'This profile copies a master — direct trading is off.';

  // With a real master, orders are placed in its own terminal and only copied from
  // there — the ticket has nothing to do. The tab greys out and carries the reason,
  // and anyone already on the page is walked off it.
  var tradingTab = document.querySelector('#sidebar .nav-item[data-page="trading"]');
  tradingTab.classList.toggle('disabled', !live.direct);
  tradingTab.dataset.tip = live.direct
    ? 'Trading'
    : 'This profile copies a master terminal' + (live.feed ? ' (' + live.feed + ')' : '')
      + ' — place trades there. Direct trading (no master) turns this page back on.';
  if (!live.direct && S.page === 'trading') showPage('terminals');

  $('dot-worker').className = 'dot ' + (live.workersLive > 0 ? 'green' : 'red');
  $('status-worker').textContent = live.workersLive + '/' + live.workersTotal + ' workers';
  $('dot-feed').className = 'dot ' + (live.feed ? 'green' : 'red');
  $('status-feed').textContent = live.feed ? 'feed: ' + live.feed : 'no feed';
  $('status-copying').textContent = live.copying
    ? 'Copying to ' + slaveCount(live.receiving, live.slaves)
    : 'Copying halted';
  $('status-dry').hidden = !live.dryRun;
}

// --- the book ------------------------------------------------------------------------------
var bookDrawn = '';
var bookTickets = null; // tickets drawn last time; a row not among them flashes as new

function copiesSummary(r) {
  // What still stands behind the ticket on the slaves. 'all closed' is the cue that
  // closing the master would close nothing real; '?' is a copy that cannot be verified
  // right now (slave unreadable, or a dry run's copy, which never exists on a broker).
  var c = (r.open && r.copies) || [];
  if (!c.length) return { text: '—', cls: 'muted', title: 'no copies tracked' };
  var live = 0, closed = 0, unknown = 0;
  c.forEach(function (s) {
    if (s.state === 'live') live++;
    else if (s.state === 'closed') closed++;
    else unknown++;
  });
  var title = c.map(function (s) {
    return s.name + ' — ' + (s.state === 'unknown' ? 'unverified' : s.state);
  }).join('\n');
  if (closed === c.length) return { text: 'all closed', cls: 'cp-dead', title: title };
  var parts = [];
  if (live) parts.push(live + ' live');
  if (closed) parts.push(closed + ' closed');
  if (unknown) parts.push(unknown + ' ?');
  return {
    text: parts.join(' · '),
    cls: closed ? 'cp-part' : (live ? 'cp-live' : 'muted'),
    title: title
  };
}

function copyDetailRow(r) {
  // The numbers behind a ticket, unfolded beneath its row: one line per copy, with the
  // overview-grade figures — side, lots, open, now, levels, R, swap, P/L, breakeven — so
  // a glance does not cost a page change. A live copy's terminal name links to its own
  // page; a closed or unverified one says so and shows dashes, because nothing on a
  // broker can vouch for its numbers right now.
  // One column spec, width beside label, emitted as a <colgroup>: table-layout fixed
  // then gives every fold the identical grid — each numeric column a set number of
  // pixels, Terminal alone soaking up whatever the window adds. Auto layout cannot:
  // each fold is its own table and would size its columns by its own numbers.
  var COPY_COLS = [
    { label: 'Terminal', w: 0 },
    { label: 'State', w: 80 },
    { label: 'Ticket', w: 120 },
    { label: 'Side', w: 64 },
    { label: 'Lots', w: 68, num: true },
    { label: 'Open', w: 96, num: true },
    { label: 'Now', w: 96, num: true },
    { label: 'Stop', w: 96, num: true },
    { label: 'Target', w: 96, num: true },
    { label: 'R', w: 132, num: true },
    { label: 'Swap', w: 78, num: true },
    { label: 'P/L', w: 88, num: true },
    { label: 'Breakeven', w: 150 }
  ];
  var tr = document.createElement('tr');
  tr.className = 'copy-detail';
  var td = document.createElement('td');
  td.colSpan = 11;
  var table = document.createElement('table');
  table.className = 'copy-table';
  var cols = document.createElement('colgroup');
  var head = document.createElement('tr');
  COPY_COLS.forEach(function (spec) {
    var col = document.createElement('col');
    if (spec.w) col.style.width = spec.w + 'px';
    cols.appendChild(col);
    var th = document.createElement('th');
    th.textContent = spec.label;
    if (spec.num) th.className = 'num';
    head.appendChild(th);
  });
  table.appendChild(cols);
  table.appendChild(head);
  (r.copies || []).forEach(function (s) {
    var row = document.createElement('tr');
    function c(text, cls) {
      var x = document.createElement('td');
      if (cls) x.className = cls;
      x.textContent = text;
      row.appendChild(x);
      return x;
    }
    var name = document.createElement('td');
    if (s.state === 'live' && s.tid && s.ticket) {
      var lk = document.createElement('button');
      lk.type = 'button';
      lk.className = 'linklike';
      lk.textContent = s.name;
      lk.dataset.tip = 'Open this copy on its terminal page';
      lk.addEventListener('click', function () {
        openTerminalDetail(s.tid, 'overview', s.ticket);
      });
      name.appendChild(lk);
    } else {
      name.textContent = s.name;
    }
    row.appendChild(name);
    c(s.state === 'unknown' ? 'unverified' : s.state,
      s.state === 'live' ? 'cp-live' : s.state === 'closed' ? 'cp-dead' : 'muted');
    var d = s.stats;
    if (!d) {
      c(s.ticket ? '#' + s.ticket : '—', 'muted');
      for (var i = 0; i < 10; i++) c('—', 'muted');
      table.appendChild(row);
      return;
    }
    c('#' + d.ticket, 'muted');
    c(d.side, 'side-' + d.side);
    c(ovLots(d.lots), 'num');
    c(ovPrice(d.open, d.digits), 'num');
    c(d.now === null ? '—' : ovPrice(d.now, d.digits), 'num');
    c(ovPrice(d.sl, d.digits), 'num' + (d.sl ? (d.slHit ? ' red' : '') : ' muted'));
    c(ovPrice(d.tp, d.digits), 'num' + (d.tp ? (d.tpHit ? ' red' : '') : ' muted'));
    var rtd = document.createElement('td');
    rtd.className = 'num';
    if (d.rNow === null || d.rNow === undefined) {
      rtd.textContent = '—';
      rtd.classList.add('muted');
    } else {
      var rn = document.createElement('span');
      rn.className = d.rNow < 0 ? 'red' : d.rNow > 0 ? 'blue' : 'muted';
      rn.textContent = (d.rNow >= 0 ? '+' : '') + d.rNow.toFixed(2) + 'R';
      rtd.appendChild(rn);
      if (d.rTarget !== null && d.rTarget !== undefined) {
        var rt = document.createElement('span');
        rt.className = 'muted';
        rt.textContent = '/' + d.rTarget.toFixed(2) + 'R';
        rtd.appendChild(rt);
      }
    }
    row.appendChild(rtd);
    c(d.swap === null ? '—' : money(d.swap), 'num muted');
    c(d.profit === null ? '—' : money(d.profit),
      'num' + (d.profit !== null && d.profit < 0 ? ' red' : ''));
    var be = d.breakeven;
    c(be ? be.text : '—', be && be.tone ? be.tone : 'muted');
    table.appendChild(row);
  });
  td.appendChild(table);
  tr.appendChild(td);
  return tr;
}

// --- the modify flow ------------------------------------------------------------------------
// One Modify button, one dialog, three intents. Breakeven and partials are steps of the
// same flow — pick either first and the other offers itself before anything fires — and
// everything chosen runs in one go: the slice leaves first, at the market, then the stop
// or the target moves. Moving the levels by hand is the third door and the only one that
// needs the chart, so the dialog closes and the modify panel takes the trade.

function flowSub(r) {
  // The trade's one-line passport, on every screen: side, size, where it got in, where
  // the market is. The screens below never repeat these numbers.
  var sub = document.createElement('span');
  sub.className = 'flow-sub mono';
  var side = document.createElement('span');
  side.className = r.side === 'buy' ? 'side-buy' : 'side-sell';
  side.textContent = r.side;
  sub.appendChild(side);
  sub.appendChild(document.createTextNode(
    ' · ' + r.lots + ' lot' + (r.lots === 1 ? '' : 's') + ' · in at ' + px(r.entry)
    + (r.now === null || r.now === undefined ? '' : ' · now ' + px(r.now))));
  return sub;
}

function flowBack(label, fn) {
  var b = document.createElement('button');
  b.type = 'button';
  b.className = 'flow-back';
  b.textContent = '‹ ' + label;
  b.addEventListener('click', fn);
  return b;
}

function flowNote(text, cls) {
  var n = document.createElement('span');
  n.className = 'flow-note' + (cls ? ' ' + cls : '');
  n.textContent = text;
  return n;
}

function flowField(id, label, value, placeholder) {
  var field = document.createElement('div');
  field.className = 'field';
  var lab = document.createElement('label');
  lab.className = 'flabel';
  lab.setAttribute('for', id);
  lab.textContent = label;
  var input = document.createElement('input');
  input.id = id;
  input.autocomplete = 'off';
  input.inputMode = 'decimal';
  if (placeholder) input.placeholder = placeholder;
  input.value = value || '';
  field.appendChild(lab);
  field.appendChild(input);
  return { el: field, input: input };
}

function chipRow(labels, picked, onPick) {
  // The quick picks over a free field: pressing one writes the field, typing clears the
  // press. Styled like the ticket's segmented rows, sized for a dialog.
  var row = document.createElement('div');
  row.className = 'chip-row';
  row.setAttribute('role', 'group');
  labels.forEach(function (word) {
    var b = document.createElement('button');
    b.type = 'button';
    b.textContent = word;
    b.setAttribute('aria-pressed', String(word === picked));
    b.addEventListener('click', function () { onPick(word); });
    row.appendChild(b);
  });
  return row;
}

function syncChips(row, picked) {
  Array.prototype.forEach.call(row.children, function (b) {
    b.setAttribute('aria-pressed', String(b.textContent === picked));
  });
}

function planBox(lines) {
  // What Do it will fire, in order, before anything fires: the flow's one confirmation.
  var box = document.createElement('div');
  box.className = 'plan-box';
  var head = document.createElement('span');
  head.className = 'plan-head';
  head.textContent = lines.length > 1 ? 'Do it will, in this order' : 'Do it will';
  box.appendChild(head);
  if (!lines.length) {
    var none = document.createElement('span');
    none.className = 'muted';
    none.textContent = 'nothing yet';
    box.appendChild(none);
  }
  lines.forEach(function (text, i) {
    var line = document.createElement('span');
    line.textContent = (lines.length > 1 ? (i + 1) + ' ' : '') + text;
    box.appendChild(line);
  });
  return box;
}

function rTrigger(r, mult) {
  // Where a profit of mult R sits in price, off the trade's opening stop distance the
  // book kept; null when the book could no longer tell it. Preview only — the engine
  // prices the R itself when the arm lands.
  if (!r.risk0 || !isFinite(mult) || mult <= 0) return null;
  return r.side === 'buy' ? r.entry + mult * r.risk0 : r.entry - mult * r.risk0;
}

function planLines(r, part, be) {
  var L = [];
  if (part) {
    if (part.mode === 'now') L.push('close ' + part.pct + '% at the market');
    else if (part.mode === 'at') L.push('arm: close ' + part.pct + '% when the price touches ' + part.price);
    else if (part.mode === 'r') L.push('arm: close ' + part.pct + '% at a profit of ' + part.r + 'R');
    else if (part.mode === 'disarm') L.push('disarm the partial');
  }
  if (be) {
    if (be.mode === 'now') L.push('stop → entry (' + px(r.entry) + '), every copy at its own fill + costs');
    else if (be.mode === 'at') L.push('arm breakeven @ ' + be.price);
    else if (be.mode === 'r') L.push('arm breakeven at a profit of ' + be.r + 'R');
    else if (be.mode === 'disarm') L.push('disarm the breakeven');
    else if (be.mode === 'tp') L.push('target → entry + the copies’ costs');
  }
  return L;
}

function executePlan(r, part, be) {
  // The partial leaves (or arms) first, before any level moves: an immediate slice books
  // at today's price whatever the later step says, and a refused step never holds it up.
  // Each step answers with its own toast, so a mixed outcome reads step by step.
  var steps = [];
  if (part) {
    if (part.mode === 'now') steps.push(function () { return api().partial_close(r.ticket, String(part.pct)); });
    else if (part.mode === 'at') steps.push(function () { return api().partial_at(r.ticket, part.price, String(part.pct)); });
    else if (part.mode === 'r') steps.push(function () { return api().partial_at_r(r.ticket, part.r, String(part.pct)); });
    else if (part.mode === 'disarm') steps.push(function () { return api().partial_at(r.ticket, 0, 0); });
  }
  if (be) {
    if (be.mode === 'now') steps.push(function () { return api().breakeven_now(r.ticket); });
    else if (be.mode === 'at') steps.push(function () { return api().breakeven_at(r.ticket, be.price); });
    else if (be.mode === 'r') steps.push(function () { return api().breakeven_at_r(r.ticket, be.r); });
    else if (be.mode === 'disarm') steps.push(function () { return api().breakeven_at(r.ticket, 0); });
    else if (be.mode === 'tp') steps.push(function () { return api().exit_at_entry(r.ticket); });
  }
  (function run(i) {
    if (i >= steps.length) { poll(); return; }
    steps[i]().then(function (res) {
      toast(res.message, res.ok ? 'ok' : 'bad');
      if (!res.ok) say(res.message, 'bad');
      run(i + 1);
    });
  })(0);
}

function modifyFlow(r) {
  // Screen 1: the three intents, each with its one-line why. Nothing to type yet, so
  // the buttons are large and say what they mean.
  var body = document.createElement('div');
  body.className = 'flow';
  body.appendChild(flowSub(r));
  [{
    name: 'Breakeven',
    desc: 'protect it — the stop or the target moves to the entry, every copy’s costs included',
    fn: function () { beScreen(r, null); }
  }, {
    name: 'Take partials',
    desc: 'close a slice now, or arm one at a price or a profit in R — every copy mirrors the same fraction',
    fn: function () { partialScreen(r); }
  }, {
    name: 'Modify SL / TP',
    desc: 'move the levels — type them, or drag the lines on the chart',
    fn: function () { closeModal(); enterModify(r); }
  }].forEach(function (o) {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'opt-btn';
    var n = document.createElement('span');
    n.className = 'opt-name';
    n.textContent = o.name;
    b.appendChild(n);
    var d = document.createElement('span');
    d.className = 'opt-desc';
    d.textContent = o.desc;
    b.appendChild(d);
    b.addEventListener('click', o.fn);
    body.appendChild(b);
  });
  showModal({ title: '#' + r.ticket + ' ' + r.symbol, body: body });
}

function beScreen(r, keep) {
  // Screen 2a: three ways to breakeven. The stop movers offer a partial as the next
  // step; TP breakeven takes none (the position stays whole by definition) and
  // finishes here. The engine has the last word on every number.
  var st = keep || { mode: r.beAt ? 'at' : 'now', price: r.beAt ? px(r.beAt) : '', r: '' };
  // TP breakeven is for a trade in loss: the target waits at the entry for the price to
  // come back. In profit the price is already past the entry, so that target could never
  // rest — the card greys out rather than disappears, so the option stays learnable. The
  // feed can lag or race, so the engine still has the last word: clicked on a stale
  // "in loss" it does the best-effort thing (parks the target, or closes at the level).
  var inProfit = r.now !== null
    && (r.side === 'buy' ? r.now >= r.entry : r.now <= r.entry);
  if (inProfit && st.mode === 'tp') st.mode = 'now';
  var body = document.createElement('div');
  body.className = 'flow';
  body.appendChild(flowBack('all actions', function () { modifyFlow(r); }));
  body.appendChild(flowSub(r));
  var cards = {};
  [{
    mode: 'now', name: 'Now',
    desc: 'the stop moves right away — the book’s to its entry, every copy’s to its own fill + costs'
  }, {
    mode: 'at', name: 'When the price touches',
    desc: 'arms it — the stop moves the moment the feed gets there'
  }, {
    mode: 'r', name: 'At a profit of xR',
    desc: r.risk0
      ? 'arms it — the R is priced off the trade’s opening stop distance'
      : 'unavailable — this trade’s opening stop distance is not on record; use a price'
  }, {
    mode: 'tp', name: 'TP breakeven',
    desc: inProfit
      ? 'in profit — the price is already past the entry, so a target there could not rest; the stop movers protect it instead'
      : 'the target waits at the entry instead — out at nothing lost if the price comes back; the stop stays put'
  }].forEach(function (o) {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'opt-btn opt-card';
    if (o.mode === 'tp' && inProfit) b.disabled = true;
    if (o.mode === 'r' && !r.risk0) b.disabled = true;
    var n = document.createElement('span');
    n.className = 'opt-name';
    n.textContent = o.name;
    b.appendChild(n);
    var d = document.createElement('span');
    d.className = 'opt-desc';
    d.textContent = o.desc;
    b.appendChild(d);
    b.addEventListener('click', function () { st.mode = o.mode; sync(); });
    cards[o.mode] = b;
    body.appendChild(b);
  });
  var price = flowField('be-price', 'Breakeven when the price touches', st.price);
  price.input.addEventListener('input', function () { st.price = price.input.value.trim(); sync(); });
  body.appendChild(price.el);
  var priceNote = flowNote('', 'blue');
  body.appendChild(priceNote);
  var rChips = chipRow(['0.5', '1', '1.5', '2'], st.r, function (word) {
    rf.input.value = word;
    st.r = word;
    syncChips(rChips, word);
    sync();
  });
  body.appendChild(rChips);
  var rf = flowField('be-r', 'or any profit in R', st.r, '1');
  rf.input.addEventListener('input', function () {
    st.r = rf.input.value.trim();
    syncChips(rChips, st.r);
    sync();
  });
  body.appendChild(rf.el);
  var rNote = flowNote('', 'blue');
  body.appendChild(rNote);
  body.appendChild(flowNote('every level includes each copy’s own costs — nothing lost means after commissions', 'blue'));
  function choice() {
    if (st.mode === 'now') return { mode: 'now' };
    if (st.mode === 'tp') return { mode: 'tp' };
    if (st.mode === 'r') {
      var v = parseFloat(st.r);
      return isFinite(v) && v > 0 ? { mode: 'r', r: v } : null;
    }
    if (!st.price) return r.beAt ? { mode: 'disarm' } : null;
    return { mode: 'at', price: st.price };
  }
  function sync() {
    Object.keys(cards).forEach(function (m) {
      cards[m].setAttribute('aria-pressed', String(m === st.mode));
    });
    price.el.hidden = st.mode !== 'at';
    priceNote.hidden = st.mode !== 'at' || !r.beAt;
    priceNote.textContent = r.beAt
      ? 'armed @ ' + px(r.beAt) + ' — a new price re-arms it, an empty one disarms it'
      : '';
    rChips.hidden = st.mode !== 'r';
    rf.el.hidden = st.mode !== 'r';
    var at = rTrigger(r, parseFloat(st.r));
    rNote.hidden = st.mode !== 'r' || at === null;
    rNote.textContent = at === null ? '' : '≈ ' + px(at) + ' — armed as that price, off the opening stop distance';
    var c = choice();
    var ok = $('modal-confirm');
    ok.disabled = !c;
    ok.textContent = !c ? (st.mode === 'r' ? 'Type an R multiple' : 'Type a price')
      : c.mode === 'now' ? 'Do it — breakeven now'
        : c.mode === 'tp' ? 'Do it — target to entry'
          : c.mode === 'disarm' ? 'Do it — disarm BE'
            : c.mode === 'r' ? 'Do it — arm BE @ ' + c.r + 'R'
              : 'Do it — arm BE @ ' + c.price;
    // A partial pairs with the stop movers only: not with TP breakeven, and not with a
    // plain disarm.
    $('modal-alt').hidden = !c || c.mode === 'tp' || c.mode === 'disarm';
  }
  showModal({
    title: 'Breakeven #' + r.ticket,
    body: body,
    confirm: 'Do it',
    alt: '+ partials…',
    onConfirm: function () { executePlan(r, null, choice()); },
    onAlt: function () {
      var c = choice();
      if (c && c.mode !== 'tp' && c.mode !== 'disarm') bePartialScreen(r, st, c);
    }
  });
  sync();
}

function bePartialScreen(r, st, be) {
  // Screen 3a: the partial as an add-on to a chosen breakeven. "none" keeps it a pure
  // breakeven, so backing out of the idea never means starting over. The partial carries
  // its own trigger — now, a price, or a profit in R — independent of the breakeven's.
  var pct = 50;
  var when = { mode: 'now', price: '', r: '' };
  var beWord = be.mode === 'now' ? 'breakeven now'
    : be.mode === 'r' ? 'breakeven armed @ ' + be.r + 'R' : 'breakeven armed @ ' + be.price;
  var body = document.createElement('div');
  body.className = 'flow';
  body.appendChild(flowBack('breakeven', function () { beScreen(r, st); }));
  body.appendChild(flowNote(beWord + ', so far', 'blue'));
  var chips = chipRow(['none', '25', '50', '75'], '50', function (word) {
    field.input.value = word === 'none' ? '' : word;
    pct = word === 'none' ? 0 : parseFloat(word);
    syncChips(chips, word);
    sync();
  });
  body.appendChild(chips);
  var field = flowField('bp-pct', 'or any percent', '50', 'none');
  field.input.addEventListener('input', function () {
    var v = parseFloat(field.input.value);
    pct = isFinite(v) ? v : 0;
    syncChips(chips, field.input.value.trim() === '' ? 'none' : field.input.value.trim());
    sync();
  });
  body.appendChild(field.el);
  var ask = document.createElement('span');
  ask.className = 'flow-ask';
  ask.textContent = 'When?';
  body.appendChild(ask);
  var seg = chipRow(r.risk0 ? ['now', 'at a price', 'at xR'] : ['now', 'at a price'], when.mode,
    function (word) {
      when.mode = word;
      syncChips(seg, word);
      sync();
    });
  seg.classList.add('chip-words');
  body.appendChild(seg);
  var wPrice = flowField('bp-at', 'Close the slice when the price touches', when.price);
  wPrice.input.addEventListener('input', function () { when.price = wPrice.input.value.trim(); sync(); });
  body.appendChild(wPrice.el);
  var wR = flowField('bp-r', 'Close the slice at a profit of (R)', when.r, '1');
  wR.input.addEventListener('input', function () { when.r = wR.input.value.trim(); sync(); });
  body.appendChild(wR.el);
  var lotsNote = flowNote('', 'muted');
  body.appendChild(lotsNote);
  var plan = document.createElement('div');
  body.appendChild(plan);
  function partChoice() {
    // null: no partial (pure breakeven). false: a partial is meant but its trigger is
    // not typed yet. Otherwise the partial spec executePlan fires.
    if (!(pct > 0)) return null;
    if (when.mode === 'at a price') return when.price ? { mode: 'at', pct: pct, price: when.price } : false;
    if (when.mode === 'at xR') {
      var v = parseFloat(when.r);
      return isFinite(v) && v > 0 ? { mode: 'r', pct: pct, r: v } : false;
    }
    return { mode: 'now', pct: pct };
  }
  function pctOk() { return pct === 0 || (pct > 0 && pct < 100); }
  function valid() { return pctOk() && partChoice() !== false; }
  function sync() {
    ask.hidden = seg.hidden = !(pct > 0);
    wPrice.el.hidden = !(pct > 0) || when.mode !== 'at a price';
    wR.el.hidden = !(pct > 0) || when.mode !== 'at xR';
    lotsNote.textContent = pct > 0 && pct < 100
      ? when.mode === 'now'
        ? '≈ ' + (Math.round(r.lots * pct) / 100) + ' lots close at the market — every copy mirrors the same fraction'
        : 'the slice closes when the trigger is touched — every copy mirrors the same fraction'
      : 'every copy mirrors the same fraction';
    plan.textContent = '';
    plan.appendChild(planBox(planLines(r, valid() ? partChoice() : null, be)));
    var ok = $('modal-confirm');
    ok.disabled = !valid();
    ok.textContent = !pctOk() ? 'A percent under 100'
      : partChoice() === false ? (when.mode === 'at xR' ? 'Type an R multiple' : 'Type a price')
        : pct > 0 ? 'Do it — ' + (when.mode === 'now' ? 'close ' : 'arm ') + pct + '% & '
          + (be.mode === 'now' ? 'breakeven' : 'arm BE')
          : 'Do it — ' + beWord.replace('breakeven armed', 'arm BE');
  }
  showModal({
    title: 'Take a partial too?',
    body: body,
    confirm: 'Do it',
    onConfirm: function () { if (valid()) executePlan(r, partChoice(), be); }
  });
  sync();
  field.input.focus();
  field.input.select();
}

function partialScreen(r) {
  // Screen 2b: the partial first, then the mirror of 3a — bank the rest to breakeven
  // too? The same two steps land whichever door was picked first. The slice can leave
  // now, or arm itself at a price or a profit in R, and an armed one can be disarmed.
  var pct = 50;
  var when = { mode: 'now', price: '', r: '' };
  var st = { mode: r.beAt ? 'at a price' : 'no', price: r.beAt ? px(r.beAt) : '', r: '' };
  var body = document.createElement('div');
  body.className = 'flow';
  body.appendChild(flowBack('all actions', function () { modifyFlow(r); }));
  body.appendChild(flowSub(r));
  if (r.partialAt) {
    body.appendChild(flowNote(
      'armed: close ' + r.partialPct + '% @ ' + px(r.partialAt)
      + ' — arming again replaces it, disarm clears it', 'blue'));
  }
  var whenWords = r.risk0 ? ['now', 'at a price', 'at xR'] : ['now', 'at a price'];
  if (r.partialAt) whenWords.push('disarm');
  var seg = chipRow(whenWords, when.mode, function (word) {
    when.mode = word;
    syncChips(seg, word);
    sync();
  });
  seg.classList.add('chip-words');
  body.appendChild(seg);
  var wPrice = flowField('pf-at', 'Close the slice when the price touches', when.price);
  wPrice.input.addEventListener('input', function () { when.price = wPrice.input.value.trim(); sync(); });
  body.appendChild(wPrice.el);
  var wR = flowField('pf-r', 'Close the slice at a profit of (R)', when.r, '1');
  wR.input.addEventListener('input', function () { when.r = wR.input.value.trim(); sync(); });
  body.appendChild(wR.el);
  var rNote = flowNote('', 'blue');
  body.appendChild(rNote);
  var chips = chipRow(['25', '50', '75'], '50', function (word) {
    field.input.value = word;
    pct = parseFloat(word);
    syncChips(chips, word);
    sync();
  });
  body.appendChild(chips);
  var field = flowField('pf-pct', 'or any percent', '50');
  field.input.addEventListener('input', function () {
    var v = parseFloat(field.input.value);
    pct = isFinite(v) ? v : 0;
    syncChips(chips, field.input.value.trim());
    sync();
  });
  body.appendChild(field.el);
  var lotsNote = flowNote('', 'muted');
  body.appendChild(lotsNote);
  var lab = document.createElement('span');
  lab.className = 'flow-ask';
  lab.textContent = 'Bank the rest to breakeven too?';
  body.appendChild(lab);
  var beWords = r.risk0 ? ['no', 'now', 'at a price', 'at xR'] : ['no', 'now', 'at a price'];
  var beSeg = chipRow(beWords, st.mode, function (word) {
    st.mode = word;
    syncChips(beSeg, word);
    sync();
  });
  beSeg.classList.add('chip-words');
  body.appendChild(beSeg);
  var price = flowField('pf-be', 'Breakeven when the price touches', st.price);
  price.input.addEventListener('input', function () { st.price = price.input.value.trim(); sync(); });
  body.appendChild(price.el);
  var beR = flowField('pf-ber', 'Breakeven at a profit of (R)', st.r, '1');
  beR.input.addEventListener('input', function () { st.r = beR.input.value.trim(); sync(); });
  body.appendChild(beR.el);
  var plan = document.createElement('div');
  body.appendChild(plan);
  function partChoice() {
    // false: a trigger is meant but not typed yet; otherwise the spec executePlan fires.
    if (when.mode === 'disarm') return { mode: 'disarm' };
    if (!(pct > 0 && pct < 100)) return false;
    if (when.mode === 'at a price') return when.price ? { mode: 'at', pct: pct, price: when.price } : false;
    if (when.mode === 'at xR') {
      var v = parseFloat(when.r);
      return isFinite(v) && v > 0 ? { mode: 'r', pct: pct, r: v } : false;
    }
    return { mode: 'now', pct: pct };
  }
  function choice() {
    if (st.mode === 'now') return { mode: 'now' };
    if (st.mode === 'at a price') return st.price ? { mode: 'at', price: st.price } : null;
    if (st.mode === 'at xR') {
      var v = parseFloat(st.r);
      return isFinite(v) && v > 0 ? { mode: 'r', r: v } : null;
    }
    return undefined; // "no": leave the breakeven, armed or not, alone
  }
  function valid() { return partChoice() !== false && choice() !== null; }
  function sync() {
    var disarm = when.mode === 'disarm';
    wPrice.el.hidden = disarm || when.mode !== 'at a price';
    wR.el.hidden = disarm || when.mode !== 'at xR';
    var at = rTrigger(r, parseFloat(when.r));
    rNote.hidden = disarm || when.mode !== 'at xR' || at === null;
    rNote.textContent = at === null ? '' : '≈ ' + px(at) + ' — armed as that price, off the opening stop distance';
    chips.hidden = field.el.hidden = disarm;
    lab.hidden = beSeg.hidden = disarm;
    price.el.hidden = disarm || st.mode !== 'at a price';
    beR.el.hidden = disarm || st.mode !== 'at xR';
    lotsNote.hidden = disarm;
    lotsNote.textContent = pct > 0 && pct < 100
      ? when.mode === 'now'
        ? '≈ ' + (Math.round(r.lots * pct) / 100) + ' lots close at the market — every copy mirrors the same fraction'
        : 'the slice closes when the trigger is touched — every copy mirrors the same fraction'
      : 'every copy mirrors the same fraction';
    plan.textContent = '';
    plan.appendChild(planBox(planLines(r, partChoice() === false ? null : partChoice(),
      disarm ? undefined : choice())));
    var ok = $('modal-confirm');
    ok.disabled = !valid();
    if (disarm) {
      ok.disabled = false;
      ok.textContent = 'Do it — disarm the partial';
    } else {
      var doWord = when.mode === 'now' ? 'close ' : 'arm ';
      ok.textContent = !(pct > 0 && pct < 100) ? 'A percent under 100'
        : partChoice() === false ? (when.mode === 'at xR' ? 'Type an R multiple' : 'Type a price')
          : choice() === null ? (st.mode === 'at xR' ? 'Type an R multiple' : 'Type a price')
            : choice() === undefined ? 'Do it — ' + doWord + pct + '%'
              : 'Do it — ' + doWord + pct + '% & ' + (st.mode === 'now' ? 'breakeven' : 'arm BE');
    }
  }
  showModal({
    title: 'Partial #' + r.ticket,
    body: body,
    confirm: 'Do it',
    onConfirm: function () {
      if (when.mode === 'disarm') executePlan(r, { mode: 'disarm' }, undefined);
      else if (valid()) executePlan(r, partChoice(), choice());
    }
  });
  sync();
  field.input.focus();
  field.input.select();
}

function jumpToBook(ticket) {
  // The way back: a copy's row on a terminal page returns to its ticket in the book.
  S.focusBookTicket = ticket;
  bookDrawn = ''; // the rows may be unchanged; the flash still needs a redraw
  showPage('trading');
  if (S.live) renderBook();
}

function renderBook() {
  var rows = (S.live && S.live.book) || [];
  var open = rows.filter(function (r) { return r.open; }).length;
  $('book-summary').textContent = open + ' open · ' + (rows.length - open) + ' resting';
  $('book-empty').hidden = rows.length > 0;
  $('flatten-btn').hidden = rows.length === 0;

  var key = JSON.stringify(rows);
  if (key === bookDrawn) return;
  bookDrawn = key;

  var body = $('book-body');
  body.textContent = '';
  var seen = {};
  var focused = null;
  rows.forEach(function (r) {
    seen[r.ticket] = true;
    var tr = document.createElement('tr');
    if (bookTickets && !bookTickets[r.ticket]) tr.className = 'row-new';
    if (S.focusBookTicket && r.ticket === S.focusBookTicket) {
      tr.className = 'row-new'; // arrived by the back-link: flash as a new row would
      focused = tr;
    }
    function cell(text, cls) {
      var td = document.createElement('td');
      if (cls) td.className = cls;
      td.textContent = text;
      tr.appendChild(td);
      return td;
    }
    var status = document.createElement('td');
    var pillEl = document.createElement('span');
    pillEl.className = 'status-pill ' + (r.open ? 'open' : 'resting');
    pillEl.textContent = r.open ? 'Open' : 'Resting';
    status.appendChild(pillEl);
    tr.appendChild(status);
    // The Copies column is gone: the ticket itself unfolds the copies beneath the row,
    // each with its live numbers. The summary the column carried lives in the tip.
    var tick = document.createElement('td');
    if (r.open && (r.copies || []).length) {
      var cp = copiesSummary(r);
      var tbtn = document.createElement('button');
      tbtn.type = 'button';
      tbtn.className = 'linklike copies-dd';
      tbtn.textContent = (S.openCopies[r.ticket] ? '▾' : '▸') + ' #' + r.ticket;
      tbtn.dataset.tip = 'Copies: ' + cp.text + ' — click for their live numbers';
      tbtn.addEventListener('click', function () {
        if (S.openCopies[r.ticket]) delete S.openCopies[r.ticket];
        else S.openCopies[r.ticket] = true;
        bookDrawn = ''; // the rows are unchanged; the fold still needs a redraw
        renderBook();
      });
      tick.appendChild(tbtn);
    } else {
      tick.className = 'muted';
      tick.textContent = '#' + r.ticket;
    }
    tr.appendChild(tick);
    cell(r.symbol, 'sym');
    cell(r.side + (r.kind === 'market' ? '' : ' ' + r.kind), r.side === 'buy' ? 'side-buy' : 'side-sell');
    cell(String(r.lots));
    cell(px(r.entry));
    cell(r.sl ? px(r.sl) : '—', r.sl ? '' : 'muted');
    cell(r.tp ? px(r.tp) : '—', r.tp ? '' : 'muted');
    cell(r.open ? (r.now === null ? '—' : px(r.now))
      : (r.expiresMin === null ? 'GTC' : 'expires ' + r.expiresMin + 'm'), 'muted');

    // State reads as tags, never as button text: the buttons keep one size however much
    // the trade carries. The armed breakeven comes first; what the trade has been through
    // — partials, breakeven, moved levels — follows as chips from the book's own record.
    var tags = document.createElement('td');
    if (r.open && r.beAt) {
      var tag = document.createElement('span');
      tag.className = 'tag-chip';
      tag.textContent = 'BE @ ' + px(r.beAt);
      tag.dataset.tip = 'Breakeven armed: once the price touches ' + px(r.beAt)
        + ', the stop moves to the entry and every copy follows.';
      tags.appendChild(tag);
    }
    if (r.open && r.partialAt) {
      var ptag = document.createElement('span');
      ptag.className = 'tag-chip';
      ptag.textContent = r.partialPct + '% @ ' + px(r.partialAt);
      ptag.dataset.tip = 'Partial armed: once the price touches ' + px(r.partialAt) + ', '
        + r.partialPct + '% closes and every copy mirrors the same fraction.';
      tags.appendChild(ptag);
    }
    var TAG_CHIPS = {
      partial: { label: 'partial', tip: 'A slice was closed early; every copy mirrored the same fraction.' },
      be: { label: 'BE', tip: 'The stop sits at or past the entry: the trade can no longer lose.' },
      tpbe: { label: 'TP @ BE', tip: 'The target waits at the entry plus costs — out at nothing lost if the price comes back. A copy whose own feed is already past the level closes at market instead.' },
      sl: { label: 'SL moved', tip: 'The stop was moved by hand since the trade opened.' },
      tp: { label: 'TP moved', tip: 'The target was moved by hand since the trade opened.' }
    };
    (r.tags || []).forEach(function (word) {
      var spec = TAG_CHIPS[word];
      if (!spec) return;
      var chip = document.createElement('span');
      chip.className = 'tag-chip';
      chip.textContent = spec.label;
      chip.dataset.tip = spec.tip;
      tags.appendChild(chip);
    });
    if (!tags.childNodes.length) {
      tags.className = 'muted';
      tags.textContent = '—';
    }
    tr.appendChild(tags);

    // Two buttons, always the same two: Close (the urgent one, always one click away)
    // and Modify, the door to everything gentler — breakeven, partials, moved levels.
    var actions = document.createElement('td');
    actions.className = 'actions-cell';
    var remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'row-btn danger';
    remove.textContent = r.open ? 'Close' : 'Cancel';
    remove.addEventListener('click', function () { closeFlow(r); });
    actions.appendChild(remove);
    var mod = document.createElement('button');
    mod.type = 'button';
    mod.className = 'row-btn';
    mod.textContent = 'Modify';
    mod.dataset.tip = r.open
      ? 'Breakeven, partials, or move the stop and the target'
      : 'Change the entry, the stop, the target or the expiry';
    mod.addEventListener('click', function () {
      if (r.open) modifyFlow(r); else enterModify(r);
    });
    actions.appendChild(mod);
    tr.appendChild(actions);
    body.appendChild(tr);
    if (r.open && S.openCopies[r.ticket] && (r.copies || []).length) {
      body.appendChild(copyDetailRow(r));
    }
  });
  bookTickets = seen;
  if (focused && focused.scrollIntoView) focused.scrollIntoView({ block: 'center' });
  S.focusBookTicket = 0; // one flash; a later redraw must not hunt again
}

// --- the hover tip --------------------------------------------------------------------------
// The native title tooltip's job, redrawn in the app's own skin: anything carrying a
// data-tip shows it after a beat, centred under the element, clamped to the window.
// Display only (pointer-events: none in the CSS), so it can never swallow a click.
// The poll rebuilds the book under the pointer every tick, replacing the hovered
// element; a shown tip therefore never hides on the spot — it waits a beat for the
// replacement to arrive and adopts it seamlessly, the same trick the card popover uses.
var TIP = { at: null, timer: 0, hider: 0 };

function hideTip() {
  clearTimeout(TIP.timer);
  clearTimeout(TIP.hider);
  TIP.at = null;
  $('tip').hidden = true;
}

function wireTips() {
  var tip = $('tip');
  function showNow(el) {
    tip.textContent = el.dataset.tip;
    tip.hidden = false;
    var at = el.getBoundingClientRect();
    var w = tip.offsetWidth, h = tip.offsetHeight;
    tip.style.left = Math.max(8, Math.min(at.left + at.width / 2 - w / 2,
      window.innerWidth - w - 8)) + 'px';
    var y = at.bottom + 8;
    if (y + h > window.innerHeight - 8) y = Math.max(8, at.top - h - 8);
    tip.style.top = y + 'px';
  }
  document.addEventListener('mouseover', function (ev) {
    var el = ev.target.closest ? ev.target.closest('[data-tip]') : null;
    if (el === TIP.at) { // same anchor: cancel any hide the churn scheduled
      clearTimeout(TIP.hider);
      return;
    }
    clearTimeout(TIP.timer);
    clearTimeout(TIP.hider);
    if (!el || !el.dataset.tip) {
      // Off every tipped element. A shown tip lingers a beat instead of vanishing —
      // if this was only the table rebuilding, the replacement re-adopts it below.
      TIP.at = null;
      if (tip.hidden) return;
      TIP.hider = setTimeout(hideTip, 120);
      return;
    }
    TIP.at = el;
    if (!tip.hidden) showNow(el); // already up: follow to the new anchor, no wait, no blink
    else TIP.timer = setTimeout(function () {
      if (TIP.at === el && el.isConnected) showNow(el);
    }, 420);
  });
  document.addEventListener('mouseout', function (ev) {
    // Only the window's edge matters here (no element gains the pointer, so no
    // mouseover follows); kept gentle for the same rebuild-under-the-pointer reason.
    if (ev.relatedTarget) return;
    clearTimeout(TIP.hider);
    TIP.hider = setTimeout(hideTip, 120);
  });
  ['mousedown', 'wheel'].forEach(function (kind) {
    window.addEventListener(kind, hideTip, true);
  });
}

// --- talking to the engine -----------------------------------------------------------------
function api() { return window.pywebview.api; }

function say(message, tone) {
  S.notice = message;
  S.noticeTone = tone;
  renderTicket();
}

function toast(message, tone, ms) {
  var t = document.createElement('div');
  t.className = 'toast ' + (tone || '');
  t.textContent = message;
  $('toasts').appendChild(t);
  function leave() {
    if (!t.parentNode) return;
    t.classList.add('leaving');
    setTimeout(function () { t.remove(); }, 260);
  }
  t.addEventListener('click', leave);
  setTimeout(leave, ms || 4500);
}

// A guard acting on a copy says so the moment it happens, wherever the person is —
// not on the Guards page only, found later. The state poll carries the last couple of
// minutes of actions on every account; the first poll primes what is already old news,
// and the seen set is rebuilt from the payload each time, so it prunes itself.
function noteGuardEvents(events) {
  var seen = S.guardSeen;
  S.guardSeen = {};
  events.forEach(function (e) { S.guardSeen[e.key] = true; });
  if (seen === null) return;
  events.forEach(function (e) {
    if (seen[e.key]) return;
    var head = e.rule + ' ' + e.action
      + (e.trade ? ' ' + e.trade : '')
      + (e.slave ? ' on ' + e.slave : '');
    var tone = actionTone(e.action) === 'red' ? 'bad' : '';
    // These carry the reason a trade did not go through; give them time to be read.
    toast(head + (e.detail ? ' — ' + e.detail : ''), tone, 9000);
  });
}

// The plain failures beside them: a broker refusal, a link failure, a copy never answered —
// no guard behind it, so no rule to name. These only reached the log before; a minimum-lot
// sizing refusal on one slave was the case that showed it.
function noteProblemEvents(events) {
  var seen = S.problemSeen;
  S.problemSeen = {};
  events.forEach(function (e) { S.problemSeen[e.key] = true; });
  if (seen === null) return;
  events.forEach(function (e) {
    if (seen[e.key]) return;
    var head = (e.did || 'copy failed')
      + (e.trade ? ' ' + e.trade : '')
      + (e.slave ? ' on ' + e.slave : '');
    toast(head + (e.detail ? ' — ' + e.detail : ''), 'bad', 9000);
  });
}

// The rotation backstop's loud half: accounts drifting toward a prop firm's 30-day
// inactivity rule get one warning toast at startup (the poll carries it for its first two
// minutes; the seen set keeps it to one). After that the cards' IDLE pills carry it.
function noteIdleEvents(events) {
  var seen = S.idleSeen || {};
  S.idleSeen = {};
  events.forEach(function (e) { S.idleSeen[e.key] = true; });
  events.forEach(function (e) {
    if (seen[e.key]) return;
    toast(e.text, 'warn', 12000);
  });
}

function closeFlow(r) {
  // The red button asks first, like every gentler action already did — it is the one
  // click a slip of the hand must not fire, and it takes every copy with it.
  var body = document.createElement('div');
  var p = document.createElement('p');
  p.textContent = r.open
    ? 'Close #' + r.ticket + ' ' + r.symbol + ' ' + r.side + ' ' + r.lots
      + ' lot' + (r.lots === 1 ? '' : 's') + '? Every copy follows on the next tick.'
    : 'Cancel the resting order #' + r.ticket + ' ' + r.symbol + ' ' + r.side + ' '
      + r.kind + ' ' + r.lots + ' lot' + (r.lots === 1 ? '' : 's')
      + '? Every copy’s order goes with it.';
  body.appendChild(p);
  showModal({
    title: (r.open ? 'Close #' : 'Cancel #') + r.ticket + '?',
    body: body,
    confirm: r.open ? 'Close it' : 'Cancel the order',
    cancel: 'Keep it',
    danger: true,
    onConfirm: function () {
      act(r.open ? api().close(r.ticket) : api().cancel(r.ticket));
    }
  });
}

function flattenFlow() {
  var rows = (S.live && S.live.book) || [];
  if (!rows.length) return;
  var open = rows.filter(function (r) { return r.open; }).length;
  var body = document.createElement('div');
  var p = document.createElement('p');
  p.textContent = 'Close ' + open + ' open position' + (open === 1 ? '' : 's')
    + ' and cancel ' + (rows.length - open) + ' resting order'
    + (rows.length - open === 1 ? '' : 's') + '? Every copy follows on the next tick.';
  body.appendChild(p);
  showModal({
    title: 'Close everything?',
    body: body,
    confirm: 'Close everything',
    danger: true,
    onConfirm: function () { act(api().flatten()); }
  });
}

function act(promise) {
  promise.then(function (r) {
    toast(r.message, r.ok ? 'ok' : 'bad');
    say(r.ok ? '' : r.message, r.ok ? '' : 'bad');
    poll();
  });
}

function parseExpiry(text) {
  // Anything a person would type: "45" (minutes), "45m", "2h", "1d", "eod"; blank = GTC.
  // null means it will not read, which the ticket surfaces before placing.
  text = (text || '').trim().toLowerCase();
  if (!text || text === 'gtc' || text.indexOf('until') === 0) return 0;
  if (text === 'eod' || text.indexOf('end') === 0) {
    var now = new Date();
    var end = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 0, 0, 0);
    return Math.max(1, Math.round((end - now) / 60000));
  }
  var m = text.match(/^(\d+(?:\.\d+)?)\s*(m|min|mins|minutes?|h|hr|hrs|hours?|d|days?)?$/);
  if (!m) return null;
  var v = parseFloat(m[1]);
  if (!isFinite(v) || v <= 0) return null;
  var unit = (m[2] || 'm').charAt(0);
  if (unit === 'h') v *= 60;
  else if (unit === 'd') v *= 1440;
  return v;
}

function seedEntry() {
  // A pending ticket starts with its entry line on the chart, ready to drag: a limit on
  // the pullback side of the market, a stop on the breakout side once the stop has said
  // which way the trade points, the middle of the spread until then. Only an empty,
  // unfocused field is seeded — a number the person typed or dragged is theirs.
  if (S.mode !== 'new' || S.type === 'market') return;
  var box = $('f-entry');
  if (box.value.trim() || document.activeElement === box) return;
  var q = S.live && S.live.quote;
  if (!q) return;
  var span = 0;
  if (S.candles.length > 1) {
    var hi = -Infinity, lo = Infinity;
    S.candles.forEach(function (c) { hi = Math.max(hi, c.high); lo = Math.min(lo, c.low); });
    span = hi - lo;
  }
  if (!span) span = q.ask * 0.004;
  var stop = num($('f-stop').value);
  var side = isFinite(stop) && stop > 0 ? (stop < q.bid ? 'buy' : stop > q.ask ? 'sell' : null) : null;
  var price;
  if (side === 'buy') price = S.type === 'limit' ? q.bid - 0.15 * span : q.ask + 0.15 * span;
  else if (side === 'sell') price = S.type === 'limit' ? q.ask + 0.15 * span : q.bid - 0.15 * span;
  else price = (q.bid + q.ask) / 2;
  box.value = fmt(price);
  renderTicket();
}

function placeOrder() {
  var t = renderTicket();
  if (!t || t.problem || S.placing) return;
  S.placing = true;
  var placedSym = S.symbol;
  api().place({
    symbol: S.symbol,
    side: t.side,
    kind: S.type,
    entry: t.isPending ? num($('f-entry').value) : 0,
    sl: num($('f-stop').value),
    tp: t.tp,
    expiryMinutes: t.isPending ? (parseExpiry($('f-expiry').value) || 0) : 0
  }).then(function (r) {
    S.placing = false;
    if (r.ok) {
      memoForget(placedSym); // the plan was executed; it must not reappear on a switch back
      S.placedUntil = Date.now() + 1500;
      setTimeout(renderTicket, 1600);
      toast(r.message, 'ok');
      say('', '');
    } else {
      toast(r.message, 'bad');
      say(r.message, 'bad');
    }
    poll();
  }, function () {
    S.placing = false;
    toast('The engine did not answer; try again.', 'bad');
    say('The engine did not answer; try again.', 'bad');
  });
  renderTicket();
}

var polling = false;
function poll() {
  if (polling || !window.pywebview) return;
  polling = true;
  api().state(S.symbol, S.tf, S.watch.join(',')).then(function (live) {
    polling = false;
    S.live = live;
    noteGuardEvents(live.guardEvents || []);
    noteProblemEvents(live.problemEvents || []);
    noteIdleEvents(live.idleEvents || []);
    renderShell();
    renderWatch();
    renderBook();
    if (S.mode === 'modify' && S.modRow) {
      // The trade may have closed, filled or been partially closed under us.
      var held = null;
      (live.book || []).forEach(function (r) { if (r.ticket === S.modRow.ticket) held = r; });
      if (held === null) {
        toast('#' + S.modRow.ticket + ' is no longer in the book.', 'bad');
        exitModify();
      } else {
        S.modRow = held;
      }
    }
    seedEntry();
    renderTicket();
    if (live.quote) nudgeLastBar(live.quote.bid);
  }, function () { polling = false; });
}

var ratesBusy = false;

// --- per-symbol ticket memory ----------------------------------------------------------------
// The levels typed for a symbol follow it: switching away saves them, switching back restores
// them, so a trigger on the other stalked symbol never means retyping a plan under pressure.

function memoSave(sym) {
  // The outgoing symbol's plan, kept exactly as it stands. All-blank means no plan: a kept
  // empty memo would shadow the restore notice and hold a dead key forever.
  if (!sym || S.mode !== 'new') return;
  var stop = $('f-stop').value.trim();
  var entry = $('f-entry').value.trim();
  var tp = $('f-tp').value.trim();
  if (!stop && !entry && !tp) {
    if (S.memo[sym]) { delete S.memo[sym]; saveMemos(); }
    return;
  }
  S.memo[sym] = {
    stop: stop, entry: entry, tp: tp,
    rr: $('f-rr').value.trim(),
    expiry: $('f-expiry').value.trim(),
    type: S.type, touched: S.lastTouched,
    at: Date.now()
  };
  saveMemos();
}

function memoRestore(sym) {
  // The incoming symbol's plan, back as it was left: fields, order type and which of
  // rr/target spoke last, so the sync resumes mid-thought. Says so, with the time.
  var m = S.memo[sym];
  if (!m || Date.now() - m.at > MEMO_TTL_MS) return false;
  $('f-stop').value = m.stop;
  $('f-entry').value = m.entry;
  $('f-tp').value = m.tp;
  if (m.rr) $('f-rr').value = m.rr;
  $('f-expiry').value = m.expiry || '';
  S.type = m.type || 'market';
  document.querySelectorAll('#type-row button').forEach(function (b) {
    b.setAttribute('aria-pressed', String(b.dataset.type === S.type));
  });
  $('pending-fields').hidden = S.type === 'market';
  S.lastTouched = m.touched || 'rr';
  var when = new Date(m.at);
  var hh = ('0' + when.getHours()).slice(-2) + ':' + ('0' + when.getMinutes()).slice(-2);
  S.notice = 'Your ' + sym + ' levels are back (' + hh + ') — Reset clears them.';
  S.noticeTone = '';
  return true;
}

function memoForget(sym) {
  if (sym && S.memo[sym]) { delete S.memo[sym]; saveMemos(); }
}

// --- the candle cache ------------------------------------------------------------------------
// The last bars seen per symbol|timeframe, so switching back redraws the chart on the spot
// while the fresh request round-trips. In-memory only: restart starts clean.
var candleCache = {};

function cacheCandles(key, candles, meta) {
  var keys = Object.keys(candleCache);
  if (keys.length > 16 && !candleCache[key]) delete candleCache[keys[0]];
  candleCache[key] = { candles: candles, meta: meta || null };
}

function cacheShow() {
  var hit = candleCache[S.symbol + '|' + S.tf];
  if (!hit || !hit.candles.length) return;
  if (hit.meta) { S.meta = hit.meta; S.metaSymbol = S.symbol; }
  showCandles(hit.candles);
  setMsg('');
}

function symbolChanged(prev) {
  // A new symbol invalidates everything priced in the old one: the typed levels, the
  // bars, and the lines drawn from both. Left standing, the old stop draws thousands
  // away from the new price and the old candles pin the scale to the wrong range.
  // The old symbol's plan is saved first, and the new one's restored after — only a
  // symbol with no memory lands on a blank ticket.
  if (prev && prev !== S.symbol) memoSave(prev);
  ['f-stop', 'f-entry', 'f-tp'].forEach(function (id) { $(id).value = ''; });
  // The TP the person touched belonged to the old symbol and was just cleared with it,
  // so rr speaks for the target again — otherwise the ticket keeps deferring to a blank
  // TP field and the target line never comes back on the new symbol.
  S.lastTouched = 'rr';
  S.sideHeld = null;   // the old symbol's side must not outlive its stop
  S.sideStop = '';
  S.crossedSince = 0;
  S.candlesKey = '';
  S.meta = null;
  S.metaSymbol = '';
  showCandles([]);
  if (!memoRestore(S.symbol)) {
    S.notice = '';
    S.noticeTone = '';
  }
  cacheShow();
  renderStar();
  renderWatch();
}

// --- the watch strip -------------------------------------------------------------------------
// The symbols being stalked: the feed quotes all of them and every slave stays warm on all of
// them the whole time, so clicking a chip costs nothing — the quote is already flowing.

var watchDrawn = null; // what the chips were last built from; bids update in place

function renderWatch() {
  var row = $('watch-row');
  if (!row) return;
  var key = S.watch.join(',');
  if (key !== watchDrawn) {
    watchDrawn = key;
    row.textContent = '';
    S.watch.forEach(function (name) {
      var chip = document.createElement('div');
      chip.className = 'wchip';
      chip.dataset.sym = name;
      var go = document.createElement('button');
      go.type = 'button';
      go.className = 'wchip-go';
      go.title = 'Put ' + name + ' on the ticket';
      var nm = document.createElement('span');
      nm.textContent = name;
      var bid = document.createElement('span');
      bid.className = 'wchip-bid';
      bid.textContent = '—';
      go.appendChild(nm);
      go.appendChild(bid);
      go.addEventListener('click', function () { pickWatch(name); });
      var x = document.createElement('button');
      x.type = 'button';
      x.className = 'wchip-x';
      x.setAttribute('aria-label', 'Stop watching ' + name);
      x.textContent = '×';
      x.addEventListener('click', function () { unwatch(name); });
      chip.appendChild(go);
      chip.appendChild(x);
      row.appendChild(chip);
    });
    var note = document.createElement('span');
    note.id = 'watch-note';
    row.appendChild(note);
  }
  var quotes = {};
  ((S.live && S.live.watch) || []).forEach(function (w) { quotes[w.symbol] = w; });
  row.querySelectorAll('.wchip').forEach(function (chip) {
    var name = chip.dataset.sym;
    chip.classList.toggle('active', name === S.symbol);
    var w = quotes[name];
    var has = w && w.bid !== null && w.bid !== undefined;
    chip.querySelector('.wchip-bid').textContent =
      has ? String(Math.round(w.bid * 100000) / 100000) : '—';
  });
  var note2 = $('watch-note');
  if (note2) note2.textContent = S.watch.length + ' of ' + WATCH_CAP + ' watched';
  row.hidden = !S.watch.length;
}

function renderStar() {
  var btn = $('watch-star');
  if (!btn) return;
  btn.hidden = !S.symbol;
  var on = S.watch.indexOf(S.symbol) >= 0;
  btn.classList.toggle('on', on);
  btn.setAttribute('aria-pressed', String(on));
  btn.setAttribute('aria-label', on ? 'Stop watching ' + S.symbol : 'Watch ' + S.symbol);
}

function pickWatch(name) {
  if (S.mode === 'modify') {
    toast('Finish or cancel the modify first.', 'warn');
    return;
  }
  if (!name || name === S.symbol) return;
  var input = $('f-symbol');
  input.value = name;
  // The one input handler does the rest: memo save/restore, watch, poll, rates, title.
  input.dispatchEvent(new Event('input'));
}

function unwatch(name) {
  S.watch = S.watch.filter(function (w) { return w !== name; });
  saveWatch();
  renderStar();
  renderWatch();
  poll();
}

function pollRates() {
  if (ratesBusy || !window.pywebview) return;
  if (!S.symbol) { showCandles([]); setMsg('type a symbol to chart it'); return; }
  ratesBusy = true;
  var asked = S.symbol;
  api().rates(S.symbol, S.tf).then(function (r) {
    ratesBusy = false;
    if (r.meta && asked === S.symbol) {
      S.meta = r.meta;
      S.metaSymbol = asked;
    }
    if (r.error) { showCandles([]); setMsg(r.error); return; }
    if (r.waiting || !r.candles.length) {
      var feed = S.live && S.live.feed;
      setMsg(feed ? 'waiting for ' + feed + ' to send bars…' : 'no feed: connect an MT5 slave to chart prices');
      if (!r.candles.length) return;
    }
    setMsg('');
    showCandles(r.candles);
    if (asked === S.symbol) cacheCandles(asked + '|' + S.tf, r.candles, r.meta);
  }, function () { ratesBusy = false; });
}

function setMsg(text) { $('chart-msg').textContent = text; }

// --- the terminals page --------------------------------------------------------------------
// Who is master, who copies, what was detected: the TUI Map's job, as three drop zones.
// Dragging a card between zones is the assignment; the engine still rules on every move,
// and a refused drop bounces back with the reason in a toast.
var T = {
  live: null,       // last terminals_state() answer
  drawn: '',        // what the zones were last built from
  drag: null,       // { card, ghost, el } while a card is held
  dragPending: false, // pointer down on a card, drag not yet begun: rebuilds must wait
  rescanning: false
};
var modalOnConfirm = null;
var modalOnAlt = null;
var modalOnClose = null;

var PAGES = ['trading', 'terminals', 'guards', 'prop', 'bins', 'news', 'history', 'settings', 'help', 'tdetail'];

// --- the page polls, registered once ------------------------------------------------------
// Every nav page polls the same way: nothing while the page is elsewhere, else ask the
// bridge, keep the answer, redraw. Registering wires a poll into showPage (an immediate
// ask on arrival) and the boot intervals, so a new page is one call here, not edits in
// three places. The trading poll and the log dock's are not pages' and stay their own.
var POLLS = [];

function registerPoll(page, every, tick) {
  function gated(fresh) {
    if (!window.pywebview || S.page !== page) return;
    tick(fresh);
  }
  POLLS.push({ page: page, every: every, poll: gated });
  return gated;
}

function statePoll(page, every, fetch, store, render) {
  // The common body: one ask in flight is enough, and the answer lands in store.live.
  var busy = false;
  return registerPoll(page, every, function () {
    if (busy) return;
    busy = true;
    fetch().then(function (live) {
      busy = false;
      store.live = live;
      render();
    }, function () { busy = false; });
  });
}

function pageAct(promise, store, repoll) {
  // A page action: toast the outcome and redraw from fresh state either way.
  promise.then(function (r) {
    toast(r.message, r.ok ? 'ok' : 'bad');
    store.drawn = '';
    repoll();
  }, function () {
    toast('The engine did not answer; try again.', 'bad');
  });
}

var RET = null;
// A one-shot way back: set by a flow that sends the person to another page mid-task (the
// rule form's link to the symbol catalog), holding what it takes to resume -- the page, the
// form and what was typed. Any navigation clears it, so it never lingers past its moment;
// the flow that wants it sets it right after its own showPage call.

function updateCatBack() {
  var el = $('cat-back');
  el.hidden = !RET;
  el.textContent = RET ? '← Back to ' + RET.title : '';
}

function showPage(name) {
  if (PAGES.indexOf(name) < 0) name = 'trading';
  S.page = name;
  RET = null;
  updateCatBack();
  // A restored 'tdetail' would land with no terminal under it, so it remembers as the
  // Terminals page it came from — which its sidebar highlight already says it is.
  try {
    localStorage.setItem('dt-page', name === 'tdetail' ? 'terminals' : name);
  } catch (e) { /* fine */ }
  PAGES.forEach(function (p) { $('page-' + p).hidden = p !== name; });
  var navName = name === 'tdetail' ? 'terminals' : name;
  document.querySelectorAll('#sidebar .nav-item[data-page]').forEach(function (a) {
    var active = a.dataset.page === navName;
    a.classList.toggle('active', active);
    if (active) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  });
  POLLS.forEach(function (p) { if (p.page === name) p.poll(); });
}

var pollTerminals = statePoll('terminals', 1000, function () {
  return api().terminals_state();
}, T, function () { renderTerminals(); });

function tact(promise) {
  pageAct(promise, T, pollTerminals);
}

function money(v) {
  if (v === null || v === undefined || !isFinite(v)) return '—';
  var parts = Math.abs(v).toFixed(2).split('.');
  parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ' ');
  return (v < 0 ? '−' : '') + parts.join('.');
}

// A price for the eye. The doubles the engine computes (a padded target, a breakeven
// level) carry binary noise — 1.5483500000000001 — and String() prints all of it.
// Twelve significant digits is finer than any quote and coarser than the noise, so the
// round-trip prints the price and nothing else. Displays and prefills only; the exact
// value still goes to the engine.
function px(v) {
  if (v === null || v === undefined || !isFinite(v)) return '—';
  return String(parseFloat(Number(v).toPrecision(12)));
}

// The honest slave count: '4 of 10 slaves' while bins rest or terminals are down,
// plain '10 slaves' when every one of them would take the trade.
function slaveCount(receiving, total) {
  var word = ' slave' + (total === 1 ? '' : 's');
  if (typeof receiving === 'number' && receiving < total) {
    return receiving + ' of ' + total + word;
  }
  return total + word;
}

function renderTerminals() {
  var live = T.live;
  // From pointer-down to drop the source card must stay the element the pointer started
  // on — a rebuild in that window detaches it, and a detached card measures 0 wide, so
  // the ghost cloned from it collapsed into a scrambled strip. The rebuild waits; the
  // next poll after the drop catches everything up.
  if (!live || T.drag || T.dragPending) return;
  var key = JSON.stringify(live);
  if (key === T.drawn) return;
  T.drawn = key;

  var mc = $('master-cards');
  mc.textContent = '';
  if (live.virtual) mc.appendChild(virtualCard(live));
  else if (live.master) mc.appendChild(terminalCard(live.master, live));
  $('master-note').textContent = live.virtual
    ? 'This profile trades directly: the order ticket is the master, so no terminal can take the role.'
    : (live.master
      ? 'Only one terminal can be master. Dropping a second one here bounces back with the reason.'
      : 'none yet — drag a detected terminal here to make it the master');
  // With a master card up, the note would pad the zone's foot and push the card out of
  // line with the slave cards beside it; dropping a second terminal explains itself.
  $('master-note').hidden = !!live.master;
  drawGlance(live);

  var sc = $('slave-cards');
  sc.textContent = '';
  live.slaves.forEach(function (c) { sc.appendChild(terminalCard(c, live)); });
  $('slaves-note').hidden = live.slaves.length > 0;

  var dc = $('detected-cards');
  dc.textContent = '';
  live.detected.forEach(function (c) { dc.appendChild(terminalCard(c, live)); });
  // An empty zone means two different things: on a working profile every terminal is in
  // use, but on a fresh one nothing has been found at all — say which, or the first
  // thing a new user reads is "every terminal is assigned" over an empty app.
  $('detected-note').textContent =
    (live.detected.length || live.master || live.virtual || live.slaves.length)
      ? 'every terminal found is assigned · Rescan looks again'
      : 'none found yet — start your MT5 terminals and Rescan; a cTrader account joins through cTrader login…';
  $('detected-note').hidden = live.detected.length > 0;

  // Parked terminals have no card — they are not even spawned. Their one home is the
  // Hidden button in the DETECTED zone's header, which carries the count, opens the
  // list, and does not exist at all while nothing is hidden.
  var parked = live.parked || [];
  $('hidden-dd').hidden = !parked.length;
  if (!parked.length) $('hidden-menu').hidden = true;
  $('hidden-count').textContent = 'Hidden · ' + parked.length;
  var hr = $('hidden-rows');
  hr.textContent = '';
  parked.forEach(function (p) {
    var row = document.createElement('div');
    row.className = 'hidden-row';
    var name = document.createElement('span');
    name.className = 'hname';
    name.textContent = p.name;
    name.title = p.name;
    row.appendChild(name);
    var role = document.createElement('span');
    role.className = 'hrole';
    role.textContent = p.role === 'slave' ? 'slave' : 'unassigned';
    row.appendChild(role);
    var acct = document.createElement('span');
    acct.className = 'hacct mono';
    acct.textContent = p.account || 'not logged in';
    if (p.account) acct.title = p.account;
    row.appendChild(acct);
    var space = document.createElement('span');
    space.className = 'tcard-space';
    row.appendChild(space);
    var back = document.createElement('button');
    back.type = 'button';
    back.className = 'linklike';
    back.textContent = 'Unhide';
    back.addEventListener('click', function () { tact(api().unhide_terminal(p.tid)); });
    row.appendChild(back);
    hr.appendChild(row);
  });

  // A rebuild replaced the card the open popover was anchored to; hand it the new
  // element and the fresh numbers, so it stays up and current under the pointer.
  if (P.tid) {
    var pc = findLiveCard(P.tid);
    var pe = document.querySelector('.tcard[data-tid="' + P.tid + '"]');
    if (pc && pe) showPop(pe, pc);
    else hidePop();
  }
}

function pill(text, tone) {
  var p = document.createElement('span');
  p.className = 'pill ' + (tone || 'muted');
  p.textContent = text;
  return p;
}

function stateWord(c, live) {
  // The card's top-right word, with the TUI card's exact precedence: a link that is
  // down outranks the demo guard, which outranks a hold, which outranks a pause.
  // A claim another profile holds would arrive as a whole sentence in statusText —
  // too long for this corner, so the word stays short and the info line explains.
  if (c.loggingIn) return { text: 'logging in…', cls: 'yellow' };
  if (c.claimRefused) return { text: 'in use elsewhere', cls: 'yellow' };
  var down = c.tier === 'serious' || c.tier === 'critical' || c.tier === 'muted'
    || (c.tier === 'warning' && !c.holdReason);
  if (c.role === 'master') {
    if (down) return { text: c.statusText, cls: c.tier === 'muted' ? 'muted' : 'red' };
    return { text: 'connected', cls: 'blue' };
  }
  if (down) {
    var cls = c.tier === 'warning' ? 'yellow' : c.tier === 'muted' ? 'muted' : 'red';
    return { text: c.statusText, cls: cls };
  }
  if (c.demoBlocked) return { text: 'HELD BACK', cls: 'red' };
  if (c.holdReason) return { text: 'HELD', cls: 'red' };
  if (c.paused) return { text: 'PAUSED', cls: 'blue' };
  if (!live.copying) return { text: 'not copying', cls: 'muted' };
  if (live.dryRun) return { text: 'dry run', cls: 'yellow' };
  return { text: 'copying', cls: 'green' };
}

function cardHead(c, dotTone) {
  var head = document.createElement('div');
  head.className = 'tcard-head';
  var dot = document.createElement('span');
  dot.className = 'dot ' + (dotTone || '');
  dot.setAttribute('aria-hidden', 'true');
  head.appendChild(dot);
  var name = document.createElement('span');
  name.className = 'tcard-name';
  name.textContent = c.name;
  head.appendChild(name);
  var space = document.createElement('span');
  space.className = 'tcard-space';
  head.appendChild(space);
  return head;
}

function cardLine(cls, text) {
  var s = document.createElement('span');
  s.className = cls;
  s.textContent = text;
  return s;
}

function acctText(c) {
  return c.login
    ? c.login + (c.server ? ' · ' + c.server : '')
    : (c.isCtrader ? 'cTrader · Spotware' : 'not logged in');
}

function acctLine(c) {
  return cardLine('tcard-acct mono', acctText(c));
}

function openWord(c) {
  return c.openTrades === null ? '— open' : c.openTrades + ' open';
}

function marginRow(c) {
  // The TUI card's last line: margin ███░░░ 30%, with the guard badge at the right so
  // a card is no taller for having guards.
  var row = document.createElement('div');
  row.className = 'tcard-margin mono';
  row.appendChild(cardLine('', 'margin'));
  var bar = document.createElement('span');
  bar.className = 'mbar';
  var fill = document.createElement('span');
  var tier = { good: 'blue', warning: 'yellow', serious: 'red', critical: 'red' }[c.marginTier] || 'muted';
  fill.className = 'mbar-fill ' + tier;
  fill.style.width = c.marginUsed === null || c.marginUsed === undefined
    ? '0%' : Math.round(c.marginUsed * 100) + '%';
  bar.appendChild(fill);
  row.appendChild(bar);
  row.appendChild(cardLine('', c.marginUsed === null || c.marginUsed === undefined
    ? '—' : Math.round(c.marginUsed * 100) + '%'));
  var space = document.createElement('span');
  space.className = 'tcard-space';
  row.appendChild(space);
  // Only a guard with something to say earns this corner (the TUI's rule): GUARD 82%,
  // GUARD BREACHED, GUARD: NO NEW TRADES. The quiet rule count sits on the info line,
  // where a tight card does not squeeze it into "guards 2…".
  if (c.guard && c.guard.text) {
    var badge = cardLine('tcard-guard ' + (c.guard.tone || ''), c.guard.text);
    badge.dataset.tip = c.guard.text;
    row.appendChild(badge);
  }
  return row;
}

// --- the card's action icons ----------------------------------------------------------------
// The everyday verbs live on the card itself: at rest the corner keeps the state word, on
// hover (or keyboard focus) it gives way to this strip. The rare actions stay in the ···
// menu — the same one right-click opens, so the old reflex still works.
var ACT_ICONS = {
  pause: '<path d="M10 4v16M15 4v16"></path>',
  play: '<polygon points="6 4 20 12 6 20"></polygon>',
  hide: '<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 '
    + '5.06-5.94"></path><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 '
    + '0 1-2.16 3.19"></path><path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"></path>'
    + '<path d="M1 1l22 22"></path>',
  unlink: '<path d="M18.84 12.25l1.72-1.71a5 5 0 0 0-7.07-7.07l-1.72 1.71"></path>'
    + '<path d="M5.17 11.75l-1.71 1.71a5 5 0 0 0 7.07 7.07l1.71-1.71"></path>'
    + '<path d="M8 2v3M2 8h3M16 19v3M19 16h3"></path>',
  key: '<path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 '
    + '7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"></path>',
  launch: '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path>'
    + '<polyline points="15 3 21 3 21 9"></polyline>'
    + '<line x1="10" y1="14" x2="21" y2="3"></line>',
  dots: '<circle cx="5" cy="12" r="1.6" fill="currentColor" stroke="none"></circle>'
    + '<circle cx="12" cy="12" r="1.6" fill="currentColor" stroke="none"></circle>'
    + '<circle cx="19" cy="12" r="1.6" fill="currentColor" stroke="none"></circle>'
};

function actBtn(icon, tip, fn, cls) {
  var btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'icon-btn' + (cls ? ' ' + cls : '');
  btn.setAttribute('aria-label', tip);
  btn.dataset.tip = tip;
  var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('width', '15');
  svg.setAttribute('height', '15');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  svg.innerHTML = ACT_ICONS[icon];
  btn.appendChild(svg);
  btn.addEventListener('click', function (ev) {
    // The document's click listener closes the ctx menu; an icon that just opened it
    // (the ··· toggle) must not feed that same listener.
    ev.stopPropagation();
    fn(btn);
  });
  return btn;
}

function cardActions(c) {
  var acts = document.createElement('span');
  acts.className = 'tcard-acts';
  if (c.role === 'unassigned') {
    if (!c.isCtrader && c.hasExe && !c.assignedBy) {
      acts.appendChild(actBtn('launch',
        c.running ? 'Open: already running — bring it to the front' : 'Open the terminal',
        function () { tact(api().open_terminal(c.tid)); }));
    }
    if (c.isCtrader) {
      acts.appendChild(actBtn('key', 'Log in to cTrader…', function () { ctraderLoginFlow(); }));
    } else if (c.canSwitch && !c.loggingIn) {
      acts.appendChild(actBtn('key',
        c.login ? 'Log in to a different account…' : 'Log in to an account…',
        function () { accountLoginFlow(c); }));
    }
    acts.appendChild(actBtn('hide', 'Hide: park this terminal', function () { parkFlow(c); }));
  } else if (c.role === 'slave') {
    acts.appendChild(c.paused
      ? actBtn('play', 'Resume copying', function () { tact(api().set_pause(c.tid, false)); })
      : actBtn('pause', 'Pause: take no new trades', function () { tact(api().set_pause(c.tid, true)); }));
    acts.appendChild(actBtn('hide', 'Hide: park and disconnect…', function () { parkFlow(c); }));
    acts.appendChild(actBtn('unlink', 'Unassign: stop copying to it',
      function () { unassignFlow(c); }, 'danger'));
  } else {
    // The master: no pause, no hide (its slaves would sit copying nothing) — unassign it.
    acts.appendChild(actBtn('unlink', 'Unassign the master',
      function () { unassignFlow(c); }, 'danger'));
  }
  acts.appendChild(actBtn('dots', 'More actions', function (btn) { toggleMenuAt(c, btn); }, 'icon-dots'));
  return acts;
}

function toggleMenuAt(c, btn) {
  var menu = $('ctx-menu');
  if (!menu.hidden && menu.dataset.owner === 'card:' + c.tid) { closeMenu(); return; }
  // Hang the menu off the icon itself — right edges flush, just below — and keep the
  // card's strip up while it is open, so the two read as one control.
  var at = btn.getBoundingClientRect();
  openMenu(c, at.right, at.bottom + 4, true);
  var card = btn.closest('.tcard');
  if (card) card.classList.add('acts-open');
}

function terminalCard(c, live) {
  var el = document.createElement('article');
  el.className = 'tcard';
  el.dataset.tid = c.tid;
  el.setAttribute('aria-label', c.name);
  var dotTone = { good: 'green', warning: 'yellow', serious: 'red', critical: 'red' }[c.tier] || '';
  var head = cardHead(c, dotTone);
  // The inactivity clock speaks up only once it is worth hearing (3 weeks without a
  // fill); a quietly resting account stays a quiet card.
  if (c.idleTier) {
    head.appendChild(pill(
      (c.idleFill === false ? 'NO FILL ' : 'IDLE ') + c.idleDays + 'D', c.idleTier));
  }
  // Why this slave takes no new trades, said where its trades would show: its bin is
  // waiting for its turn on the Rotation page.
  if (c.resting) head.appendChild(pill('RESTING', 'blue'));

  if (c.role === 'unassigned') {
    // A detected terminal: what it is and whether it could connect, nothing more.
    if (c.ownedBy) {
      // Another profile's terminal or account: the card says so up front, instead of
      // letting a drag to a zone collect the refusal. ASSIGNED is the harder word —
      // the whole install is in use there, so even switching accounts is off.
      el.classList.add('tcard-owned');
      head.appendChild(pill((c.assignedBy ? 'ASSIGNED · ' : 'OWNED · ') + c.ownedBy, 'yellow'));
    } else if (c.isCtrader) head.appendChild(pill('SLAVE ONLY', 'muted'));
    else if (!c.hasExe) head.appendChild(pill('NOT INSTALLED', 'muted'));
    else if (!c.login) head.appendChild(pill('NO ACCOUNT', 'muted'));
    head.appendChild(cardActions(c));
    el.classList.add('has-acts');
    el.appendChild(head);
    el.appendChild(acctLine(c));
    var said, saidCls = 'tcard-info';
    if (c.assignedBy) {
      // Only a closed profile can be taken from; open, the change belongs there.
      said = 'assigned by profile ‘' + c.assignedBy + '’ — ' + (c.ownerOpen
        ? 'that window is open: unassign or hide it there'
        : 'unassign or hide it there, or take ownership under ···');
      saidCls += ' yellow';
    } else if (c.ownedBy) {
      said = 'its account is profile ‘' + c.ownedBy + '’s — log in to another '
        + 'account here' + (c.ownerOpen ? '' : ', or take ownership under ···');
      saidCls += ' yellow';
    } else if (!c.hasExe && !c.isCtrader) said = 'found in config · cannot be launched from here';
    else {
      said = c.login ? 'logged in' : 'not logged in';
      if (c.isCtrader) said += ' · can copy, cannot feed';
      else if (c.running) said += ' · open';
    }
    el.appendChild(cardLine(saidCls, said));
    if (c.loggingIn) {
      el.appendChild(cardLine('tcard-login yellow', 'logging in…'));
    }
    wireCard(el, c);
    return el;
  }

  // An assigned card reads like the TUI's: state word top-right, the balance big, the
  // floating line under it, then risk · open, then the margin bar. Every row has its
  // fixed place, so cards line up with each other whatever their content.
  var word = stateWord(c, live);
  if (word.cls !== 'muted') el.classList.add('edge-' + word.cls);
  if (c.ownedBy) el.classList.add('tcard-owned');
  head.appendChild(cardLine('tcard-word ' + word.cls, word.text));
  head.appendChild(cardActions(c));
  el.classList.add('has-acts');
  el.appendChild(head);
  el.appendChild(acctLine(c));
  el.appendChild(cardLine('tcard-big mono', c.balance === null ? '—' : money(c.balance)));

  var pl = c.floatingPl;
  var plSaid = pl === null || pl === undefined
    ? '— floating'
    : (pl >= 0 ? '+' : '') + money(pl) + ' floating';
  var plCls = pl > 0 ? 'green' : pl < 0 ? 'red' : 'muted';
  el.appendChild(cardLine('tcard-float mono ' + plCls, plSaid));

  var info, infoCls = 'tcard-info', infoTitle = '';
  if (c.claimRefused) {
    // The whole story in one line: whose it is, and what would change that. An owned
    // account never frees itself -- ownership survives the other window closing --
    // and taking it over is only on offer while the owner's window is closed.
    info = c.ownedBy
      ? c.claimRefused + ' — read-only here; ' + (c.ownerOpen
        ? 'free it in that window'
        : 'take ownership under ···')
      : c.claimRefused + ' — frees itself when that app closes';
    infoTitle = info;
    infoCls += ' yellow';
  } else if (c.role === 'slave') {
    if (c.demoBlocked) {
      info = 'not a demo — allow live trading under the card’s ··· menu';
      infoCls += ' red';
    } else if (c.holdReason) {
      info = c.holdReason;
      infoCls += ' yellow';
    } else {
      // The rule count lives here, where there is room — the margin line's corner is
      // kept for a guard that is actually saying something.
      var ruled = c.guard && c.guard.rules
        ? ' · ' + c.guard.rules + ' guard rule' + (c.guard.rules === 1 ? '' : 's') : '';
      info = (c.risk ? c.risk + ' · ' : '') + openWord(c) + ruled;
    }
  } else {
    info = openWord(c) + ' · feeds ' + slaveCount(live.receiving, live.slaves.length);
  }
  var infoLine = cardLine(infoCls, info);
  if (infoTitle) infoLine.dataset.tip = infoTitle;
  el.appendChild(infoLine);
  el.appendChild(marginRow(c));

  wireCard(el, c);
  return el;
}

function virtualCard(live) {
  var el = document.createElement('article');
  el.className = 'tcard tcard-still edge-blue';
  var v = live.virtual;
  var head = cardHead({ name: 'Direct trading' }, v.feed ? 'green' : 'red');
  head.appendChild(cardLine('tcard-word ' + (v.feed ? 'blue' : 'red'),
    v.feed ? 'feed ' + v.feed : 'no feed'));
  el.appendChild(head);
  el.appendChild(cardLine('tcard-acct', 'you are the master'));
  el.appendChild(cardLine('tcard-book',
    v.positions ? v.positions + ' open · ' + v.orders + ' resting' : 'nothing open'));
  var feeds = 'feeds ' + slaveCount(live.receiving, live.slaves.length);
  el.appendChild(cardLine('tcard-info',
    feeds + (v.feed ? '' : ' · connect an MT5 slave for prices')));
  // The fleet totals and the rotation headline used to ride this card; they moved to
  // the glance panel below the zone, where the column had dead space to spend.

  var go = document.createElement('button');
  go.type = 'button';
  go.className = 'row-btn tcard-btn';
  go.textContent = 'Order ticket';
  go.addEventListener('click', function () { showPage('trading'); });
  el.appendChild(go);
  return el;
}

// --- the glance panel -----------------------------------------------------------------------
// The master column's foot used to be dead space whenever the slaves grid ran deeper
// than the one master card (user call 2026-12-01). The fleet's one readout lives there
// now: the rotation's headline, who is receiving, and the connected slaves' combined
// money — the twelve cards' story without reading twelve cards. Read-only, and not a
// .zone, so a dragged card cannot land on it.
function glanceRow(dl, label, text, cls, onClick) {
  var row = document.createElement('div');
  row.className = 'glance-row';
  var dt = document.createElement('dt');
  dt.textContent = label;
  var dd = document.createElement('dd');
  if (cls) dd.className = cls;
  if (onClick) {
    // The one actionable row (the rotate advisory): the sentence itself is the way
    // there, so knowing what to do and doing it are the same gesture.
    var go = document.createElement('button');
    go.type = 'button';
    go.className = 'linklike' + (cls ? ' ' + cls : '');
    go.textContent = text;
    go.addEventListener('click', onClick);
    dd.appendChild(go);
  } else {
    dd.textContent = text;
  }
  dd.title = text; // the row clips to one line; the full sentence survives as the tip
  row.appendChild(dt);
  row.appendChild(dd);
  dl.appendChild(row);
}

function drawGlance(live) {
  var g = $('fleet-glance');
  g.textContent = '';
  var eq = 0, fl = 0, connected = 0, worst = null, resting = 0;
  live.slaves.forEach(function (s) {
    if (s.resting) resting++;
    if (s.equity === null || s.equity === undefined) return;
    connected++;
    eq += s.equity;
    if (s.floatingPl !== null && s.floatingPl !== undefined) fl += s.floatingPl;
    if (s.marginUsed !== null && s.marginUsed !== undefined) {
      worst = worst === null ? s.marginUsed : Math.max(worst, s.marginUsed);
    }
  });
  var rot = live.rotation;
  // Nothing worth a panel without a master in place and slaves to count; with slaves
  // the panel always shows — even all-disconnected, "receiving 0 of 3" is the story.
  var worth = live.hasMaster && (live.slaves.length > 0 || rot);
  g.hidden = !worth;
  if (!worth) return;

  var h = document.createElement('h2');
  h.textContent = 'FLEET';
  g.appendChild(h);

  var dl = document.createElement('dl');
  if (rot) {
    var said = rot.bin + (rot.retired ? ' stopped' : ' live')
      + ' · ' + rot.terminals + ' terminal' + (rot.terminals === 1 ? '' : 's');
    if (!rot.retired && rot.due) {
      said += ' · period up';
    } else if (!rot.retired && rot.daysLeft !== null && rot.daysLeft !== undefined) {
      said += ' · turns in ' + rot.daysLeft + 'd';
    }
    glanceRow(dl, 'bin', said, rot.retired ? 'red' : '');
    // The period-up advisory: the dashboard says what to do about it, so nobody has
    // to visit the Rotation page to learn the wheel is waiting on them. With auto
    // handover on it is reassurance instead — the engine makes the move itself.
    if (rot.due && !rot.retired) {
      var next = rot.next || 'the next bin';
      if (rot.waking) {
        glanceRow(dl, 'rotate', 'handing over — terminals waking, live when they connect');
      } else if (rot.auto) {
        glanceRow(dl, 'rotate', 'hands over to ' + next + ' at the next flat moment');
      } else {
        glanceRow(dl, 'rotate', 'period is up — activate ' + next + ' on the Rotation page',
          'yellow', function () { showPage('bins'); });
      }
    }
    if (resting) {
      glanceRow(dl, 'resting', resting + ' slave' + (resting === 1 ? ' sits' : 's sit')
        + ' this turn out');
    }
  }
  glanceRow(dl, 'receiving', slaveCount(live.receiving, live.slaves.length));
  g.appendChild(dl);

  if (connected) {
    var moneyBox = document.createElement('div');
    moneyBox.className = 'glance-money';
    moneyBox.appendChild(cardLine('glance-big mono', money(eq)));
    var flCls = fl > 0 ? 'green' : fl < 0 ? 'red' : 'muted';
    moneyBox.appendChild(cardLine('glance-float mono ' + flCls,
      (fl >= 0 ? '+' : '') + money(fl) + ' floating'));
    moneyBox.appendChild(cardLine('glance-cap',
      'across ' + connected + ' connected'
      + (worst ? ' · worst margin ' + Math.round(worst * 100) + '%' : '')));
    g.appendChild(moneyBox);
  }
}

// --- the card's hover popover ---------------------------------------------------------------
// The cards keep every row to one clipped line so they line up; the popover is the full
// readout — the whole server name, equity, the exact margin, the guard's word, and any
// hold or claim sentence unabridged. It is display only (pointer-events: none in the
// CSS), so it can never swallow a hover or a drag, and it re-anchors itself across the
// rebuilds the poll causes, so it does not flicker while held open.
var P = { tid: null, el: null, show: 0, hide: 0 };

function findLiveCard(tid) {
  var live = T.live;
  if (!live) return null;
  if (live.master && live.master.tid === tid) return live.master;
  var pools = [live.slaves, live.detected];
  for (var p = 0; p < pools.length; p++)
    for (var i = 0; i < pools[p].length; i++)
      if (pools[p][i].tid === tid) return pools[p][i];
  return null;
}

function popDiv(cls, text) {
  var d = document.createElement('div');
  d.className = cls;
  if (text !== undefined) d.textContent = text;
  return d;
}

function popHr() {
  var h = document.createElement('hr');
  h.className = 'pop-hr';
  return h;
}

function popGauge(c) {
  var wrap = document.createElement('span');
  wrap.className = 'pop-gauge';
  var bar = document.createElement('span');
  bar.className = 'mbar';
  var fill = document.createElement('span');
  var tier = { good: 'blue', warning: 'yellow', serious: 'red', critical: 'red' }[c.marginTier] || 'muted';
  fill.className = 'mbar-fill ' + tier;
  fill.style.width = c.marginUsed === null || c.marginUsed === undefined
    ? '0%' : Math.min(100, Math.round(c.marginUsed * 100)) + '%';
  bar.appendChild(fill);
  wrap.appendChild(bar);
  wrap.appendChild(document.createTextNode(c.marginUsed === null || c.marginUsed === undefined
    ? '—' : (c.marginUsed * 100).toFixed(1).replace(/\.0$/, '') + '%'));
  return wrap;
}

function popContent(c, live) {
  var frag = document.createDocumentFragment();

  var head = popDiv('pop-head');
  var dot = document.createElement('span');
  dot.className = 'dot ' + ({ good: 'green', warning: 'yellow', serious: 'red', critical: 'red' }[c.tier] || '');
  dot.setAttribute('aria-hidden', 'true');
  head.appendChild(dot);
  var name = document.createElement('span');
  name.className = 'pop-name';
  name.textContent = c.name;
  head.appendChild(name);
  var word = null;
  if (c.role === 'unassigned') {
    var tag = c.isCtrader ? 'SLAVE ONLY' : !c.hasExe ? 'NOT INSTALLED' : !c.login ? 'NO ACCOUNT' : '';
    if (tag) head.appendChild(cardLine('pop-word muted', tag));
  } else {
    word = stateWord(c, live);
    head.appendChild(cardLine('pop-word ' + word.cls, word.text));
  }
  frag.appendChild(head);
  frag.appendChild(popDiv('pop-acct', acctText(c)));

  if (c.role === 'unassigned') {
    // The card's info line, with room to finish its sentence.
    var said;
    if (!c.hasExe && !c.isCtrader) said = 'found in config · cannot be launched from here';
    else {
      said = c.login ? 'logged in' : 'not logged in';
      if (c.isCtrader) said += ' · can copy, cannot feed';
    }
    frag.appendChild(popDiv('pop-status', said));
  } else {
    if (c.statusText && c.statusText !== word.text) frag.appendChild(popDiv('pop-status', c.statusText));

    frag.appendChild(popHr());
    var dl = document.createElement('dl');
    dl.className = 'pop-grid';
    function row(label, node) {
      var dt = document.createElement('dt');
      dt.textContent = label;
      dl.appendChild(dt);
      var dd = document.createElement('dd');
      dd.appendChild(node);
      dl.appendChild(dd);
    }
    var bal = document.createElement('span');
    bal.textContent = c.balance === null ? '—' : money(c.balance);
    if (c.currency) {
      var cur = document.createElement('span');
      cur.className = 'pop-cur';
      cur.textContent = c.currency;
      bal.appendChild(cur);
    }
    row('balance', bal);
    row('equity', document.createTextNode(
      c.equity === null || c.equity === undefined ? '—' : money(c.equity)));
    var pl = c.floatingPl;
    row('floating', cardLine(pl > 0 ? 'green' : pl < 0 ? 'red' : 'muted',
      pl === null || pl === undefined ? '—' : (pl >= 0 ? '+' : '') + money(pl)));
    row('margin', popGauge(c));
    frag.appendChild(dl);

    frag.appendChild(popHr());
    var copy = popDiv('pop-copy');
    if (c.role === 'slave') {
      var risk = document.createElement('b');
      risk.textContent = c.risk || 'risk —';
      copy.appendChild(risk);
      var rules = c.guard ? c.guard.rules : 0;
      copy.appendChild(document.createTextNode(' · ' + openWord(c) + ' · '
        + rules + ' guard rule' + (rules === 1 ? '' : 's')));
      if (c.guard && c.guard.text) {
        copy.appendChild(document.createTextNode(' — '));
        copy.appendChild(cardLine('mono ' + (c.guard.tone || ''), c.guard.text));
      }
    } else {
      copy.textContent = openWord(c) + ' · feeds ' + slaveCount(live.receiving, live.slaves.length);
    }
    frag.appendChild(copy);
  }

  // Anything wrong gets its whole sentence, stacked in the card's own precedence.
  if (c.claimRefused) {
    frag.appendChild(popDiv('pop-alert', c.claimRefused + ' — frees itself when that app closes'));
  }
  if (c.demoBlocked) {
    frag.appendChild(popDiv('pop-alert red', 'not a demo account — allow live trading under the card’s ··· menu'));
  }
  if (c.holdReason) frag.appendChild(popDiv('pop-alert', c.holdReason));

  var facts = [];
  if (c.role === 'slave') {
    facts.push(c.allowLive ? 'live trading allowed' : 'demo-only (live trading not allowed)');
    if (c.paused) facts.push('paused');
    if (live.dryRun) facts.push('dry run');
    facts.push(live.copying ? 'copying on' : 'copying halted');
  } else if (c.role === 'master') {
    facts.push(live.copying ? 'copying on' : 'copying halted');
  } else if ((c.hasExe || c.isCtrader) && c.login) {
    facts.push('ready to connect — drag it to a zone above');
  }
  if (facts.length) frag.appendChild(popDiv('pop-foot', facts.join(' · ')));
  return frag;
}

function placePop(el) {
  // Prefer the card's right; flip left, then drop below, and clamp to the window.
  var pop = $('tcard-pop');
  var r = el.getBoundingClientRect();
  var pw = pop.offsetWidth, ph = pop.offsetHeight, gap = 10, pad = 12;
  var x = r.right + gap, y = r.top;
  if (x + pw > window.innerWidth - pad) x = r.left - gap - pw;
  if (x < pad) {
    x = Math.min(Math.max(pad, r.left), window.innerWidth - pw - pad);
    y = r.bottom + gap;
  }
  if (y + ph > window.innerHeight - pad) y = Math.max(pad, window.innerHeight - ph - pad);
  pop.style.left = x + 'px';
  pop.style.top = y + 'px';
}

function showPop(el, c) {
  var live = T.live;
  if (!live || T.drag || T.dragPending || !$('ctx-menu').hidden) return;
  var pop = $('tcard-pop');
  pop.textContent = '';
  pop.appendChild(popContent(c, live));
  pop.hidden = false;
  P.tid = c.tid;
  P.el = el;
  placePop(el);
}

function hidePop() {
  clearTimeout(P.show);
  clearTimeout(P.hide);
  P.tid = null;
  P.el = null;
  $('tcard-pop').hidden = true;
}

function wirePop(el, c) {
  el.addEventListener('mouseenter', function () {
    clearTimeout(P.show);
    clearTimeout(P.hide);
    // Already open on another card: follow the pointer at once, no second wait.
    if (P.tid) showPop(el, c);
    else P.show = setTimeout(function () { showPop(el, c); }, 250);
  });
  el.addEventListener('mouseleave', function () {
    clearTimeout(P.show);
    P.hide = setTimeout(hidePop, 120);
  });
}

document.addEventListener('keydown', function (e) {
  if (e.key === 'Escape') hidePop();
  if (e.key === 'F1') { e.preventDefault(); showPage('help'); }
});
window.addEventListener('scroll', function () {
  if (P.tid) hidePop();
}, true);

// --- dragging a card between zones ---------------------------------------------------------
function wireCard(el, c) {
  // Only an assigned card earns the hover readout: it holds equity, the exact margin
  // and the guard's word. An unassigned card's popover would only repeat the card.
  if (c.role !== 'unassigned') wirePop(el, c);
  // The ··· menu belongs to this card: while it is open the icon strip stays up and
  // the ··· reads pressed, across the rebuilds the poll causes.
  var menu = $('ctx-menu');
  if (!menu.hidden && menu.dataset.owner === 'card:' + c.tid) el.classList.add('acts-open');
  el.addEventListener('contextmenu', function (ev) {
    ev.preventDefault();
    openMenu(c, ev.clientX, ev.clientY);
  });
  // The browser must never start its own drag of the card's text — a native drag eats
  // the pointer events and strands our ghost mid-screen.
  el.addEventListener('dragstart', function (ev) { ev.preventDefault(); });
  el.addEventListener('pointerdown', function (ev) {
    if (ev.button !== 0 || ev.target.closest('button')) return;
    hidePop();
    var startX = ev.clientX, startY = ev.clientY;
    var started = false;
    T.dragPending = true;
    function letGo() {
      T.dragPending = false;
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
      window.removeEventListener('pointercancel', cancel);
    }
    function move(e) {
      if (!started) {
        if (Math.abs(e.clientX - startX) < 6 && Math.abs(e.clientY - startY) < 6) return;
        started = true;
        if (c.role === 'unassigned' && c.ownedBy) {
          // The drag could only end in a refusal: say it at the grab instead.
          letGo();
          var door = c.ownerOpen
            ? 'that profile is open — free it in its window'
            : 'take ownership from its ··· menu';
          toast(c.assignedBy
            ? 'this terminal is assigned by profile ‘' + c.assignedBy + '’ — it cannot '
              + 'be used here; unassign or hide it there, or ' + door
            : 'its account is owned by profile ‘' + c.ownedBy + '’ — it cannot '
              + 'be assigned here; log it into another account, or ' + door, 'bad');
          return;
        }
        beginDrag(el, c, e);
      }
      moveDrag(e);
    }
    function up(e) {
      letGo();
      if (started) { endDrag(e); return; }
      // A plain click — the pointer never left the 6px threshold — opens the
      // terminal's own page: its settings, or what it needs before it has any.
      openTerminalDetail(c.tid);
    }
    function cancel() {
      letGo();
      if (started) cleanupDrag();
    }
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
    window.addEventListener('pointercancel', cancel);
    ev.preventDefault();
  });
}

function beginDrag(el, c, e) {
  closeMenu();
  hidePop();
  if (!el.isConnected) {
    // A rebuild slipped in before the hold took effect: the grabbed element is out of
    // the page. Its replacement carries the same terminal, so the drag follows it.
    el = document.querySelector('.tcard[data-tid="' + c.tid + '"]') || el;
  }
  var width = el.getBoundingClientRect().width;
  var ghost = el.cloneNode(true);
  ghost.className = 'tcard tcard-ghost';
  if (width) ghost.style.width = width + 'px';
  document.body.appendChild(ghost);
  el.classList.add('drag-src');
  document.body.classList.add('dragging-terminals');
  T.drag = { card: c, ghost: ghost, el: el, x: e.clientX, y: e.clientY };
  moveDrag(e);
  revealDrop(c);
  requestAnimationFrame(dragEdgeScroll);
}

// With enough terminals the DETECTED grid fills the window, and a grab can find MASTER
// and SLAVES scrolled clean out of sight — nothing visible to drop on. The grab brings
// the card's destination back: the zones row for a detected card, the DETECTED zone for
// an assigned card on its way out.
function revealDrop(c) {
  var target = $(c.role === 'unassigned' ? 'zones-row' : 'zone-detected');
  var main = $('main');
  if (!target || !main) return;
  var t = target.getBoundingClientRect(), m = main.getBoundingClientRect();
  var shown = Math.min(t.bottom, m.bottom) - Math.max(t.top, m.top);
  if (shown >= Math.min(t.height, 120)) return; // enough of it already on screen to hit
  target.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// While a card is held near the top or bottom edge the page keeps scrolling, so a drop
// zone beyond the fold stays reachable without letting go. The loop lives exactly as
// long as the drag does.
function dragEdgeScroll() {
  var drag = T.drag;
  if (!drag) return;
  var m = $('main').getBoundingClientRect();
  var band = 70, dy = 0;
  if (drag.y < m.top + band) dy = -Math.ceil((m.top + band - drag.y) / 4);
  else if (drag.y > m.bottom - band) dy = Math.ceil((drag.y - (m.bottom - band)) / 4);
  if (dy) $('main').scrollTop += dy;
  // The reveal scroll and the edge scroll both move the page under a pointer that may
  // be holding still — the highlight is re-aimed every frame so it stays true.
  placeDrag();
  requestAnimationFrame(dragEdgeScroll);
}

function zoneAt(x, y) {
  var at = document.elementFromPoint(x, y);
  return at ? at.closest('.zone') : null;
}

function zoneUnder(e) { return zoneAt(e.clientX, e.clientY); }

function moveDrag(e) {
  if (!T.drag) return;
  T.drag.x = e.clientX;
  T.drag.y = e.clientY;
  placeDrag();
}

// The ghost and the drop highlight follow whichever moved last — the pointer, or the
// page scrolling underneath a pointer that is holding still.
function placeDrag() {
  var drag = T.drag;
  if (!drag) return;
  drag.ghost.style.left = (drag.x + 10) + 'px';
  drag.ghost.style.top = (drag.y - 20) + 'px';
  var over = zoneAt(drag.x, drag.y);
  document.querySelectorAll('.zone').forEach(function (z) {
    z.classList.toggle('drop-hot', z === over);
  });
}

function cleanupDrag() {
  var drag = T.drag;
  if (!drag) return null;
  T.drag = null;
  drag.ghost.remove();
  drag.el.classList.remove('drag-src');
  document.body.classList.remove('dragging-terminals');
  document.querySelectorAll('.zone').forEach(function (z) { z.classList.remove('drop-hot'); });
  return drag;
}

function endDrag(e) {
  var drag = cleanupDrag();
  if (!drag) return;
  var zone = zoneUnder(e);
  if (!zone) return;
  var c = drag.card;
  var want = zone.dataset.zone;
  if (want === 'master' && c.role !== 'master') tact(api().assign_master(c.tid));
  else if (want === 'slaves' && c.role !== 'slave') tact(api().assign_slave(c.tid));
  else if (want === 'detected' && c.role !== 'unassigned') unassignFlow(c);
}

// --- the card's menu and the asking dialogs -------------------------------------------------
function closeMenu() {
  var menu = $('ctx-menu');
  menu.hidden = true;
  menu.dataset.owner = '';
  document.querySelectorAll('.tcard.acts-open').forEach(function (el) {
    el.classList.remove('acts-open');
  });
}

function openMenu(c, x, y, alignRight) {
  var live = T.live;
  if (!live) return;
  hidePop();
  $('tip').hidden = true; // the ··· tooltip would sit right on the opening menu
  var menu = $('ctx-menu');
  menu.dataset.owner = 'card:' + c.tid;
  menu.textContent = '';
  var head = document.createElement('span');
  head.className = 'menu-head';
  head.textContent = c.name + (c.login ? ' · ' + c.login : '');
  menu.appendChild(head);

  var items = menuItems(c, live);
  items.forEach(function (item) {
    if (item.sep) {
      var sep = document.createElement('div');
      sep.className = 'menu-sep';
      sep.setAttribute('aria-hidden', 'true');
      menu.appendChild(sep);
      return;
    }
    if (!item.fn) {
      var note = document.createElement('span');
      note.className = 'menu-note';
      note.textContent = item.label;
      menu.appendChild(note);
      return;
    }
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.setAttribute('role', 'menuitem');
    btn.className = item.cls || '';
    btn.textContent = item.label;
    btn.addEventListener('click', function () {
      closeMenu();
      item.fn();
    });
    menu.appendChild(btn);
  });

  menu.hidden = false;
  // Clamp to the window once its size is real; alignRight hangs the menu's right edge
  // on x — the ··· icon's — the way every dropdown on the page opens.
  var w = menu.offsetWidth, h = menu.offsetHeight;
  if (alignRight) x -= w;
  menu.style.left = Math.max(8, Math.min(x, window.innerWidth - w - 8)) + 'px';
  menu.style.top = Math.max(8, Math.min(y, window.innerHeight - h - 8)) + 'px';
}

function menuItems(c, live) {
  var items = [];
  function does(label, fn, cls) { items.push({ label: label, fn: fn, cls: cls }); }
  function says(label) { items.push({ label: label }); }

  // The everyday verbs — pause, hide, unassign, log in — are the card's icons now
  // (cardActions); this menu, behind ··· and right-click alike, keeps the rare rest.
  function takeOwn() {
    if (!c.ownedBy) return;
    if (c.ownerOpen) {
      // An open profile is never taken from: the change belongs in its window.
      says('profile ‘' + c.ownedBy + '’ has it and is open — unassign or hide it there');
      return;
    }
    var what = c.assignedBy ? 'it is assigned by' : 'its account is owned by';
    does('Take ownership: ' + what + ' profile ‘' + c.ownedBy + '’…', function () {
      confirmModal(
        'Take ownership of ' + (c.accountName || c.name),
        (c.assignedBy
          ? 'This terminal is assigned by profile ‘' + c.assignedBy + '’, so nothing can '
            + 'be done with it here. '
          : 'This account is owned by profile ‘' + c.ownedBy + '’, so it is read-only here. ')
        + 'That profile’s window is closed, so nothing is interrupted now. Taking it '
        + 'makes it this profile’s: when that profile next opens, it will not reconnect '
        + 'to it, and any copies it left stay open there, unmanaged.',
        'Take ownership', true,
        function () { tact(api().take_ownership(c.tid)); }
      );
    }, 'danger');
  }
  if (c.role === 'unassigned') {
    if (c.ownedBy) {
      // Theirs, so no assign verbs: the only honest offers are the name and the takeover.
      says(c.assignedBy
        ? 'assigned by profile ‘' + c.assignedBy + '’ — nothing can be done with it here'
        : 'its account is profile ‘' + c.ownedBy + '’s — log it into another account first');
    } else if (c.isCtrader) {
      if (live.hasMaster) does('Make it a slave', function () { tact(api().assign_slave(c.tid)); });
      else says('a cTrader account can only be a slave: make an MT5 master first');
    } else if (!c.hasExe) {
      says('not installed here, so it cannot be launched');
    } else if (live.hasMaster) {
      does('Make it a slave', function () { tact(api().assign_slave(c.tid)); });
    } else {
      does('Make it the master', function () { tact(api().assign_master(c.tid)); });
    }
    if (!c.isCtrader && c.hasExe && !c.assignedBy) {
      does(c.running
        ? 'The terminal is open — bring it to the front'
        : 'Open the terminal (it stays unassigned)',
        function () { tact(api().open_terminal(c.tid)); });
    }
    if (c.login) {
      does(c.accountName ? 'Rename this account…' : 'Name this account…',
        function () { accountNameFlow(c); });
    }
    takeOwn();
    return items;
  }

  does('Overview — its own page', function () { openTerminalDetail(c.tid); });
  does('Settings', function () { openTerminalDetail(c.tid, 'settings'); });
  if (c.login) {
    does(c.accountName ? 'Rename this account…' : 'Name this account…',
      function () { accountNameFlow(c); });
  }
  if (c.role === 'slave' && c.orphans) {
    does('Acknowledge orphans: sign off its untracked positions', function () {
      tact(api().acknowledge_orphans(c.tid));
    });
  }
  if (c.allowLive) {
    does('Live trading is allowed — turn it off', function () { liveOverrideFlow(c, false); });
  } else if (c.role === 'slave' && c.demoBlocked) {
    does('Allow live trading: not a demo account…', function () { liveOverrideFlow(c, true); });
  }
  if (c.statusText !== 'connected') {
    does('Reconnect to the terminal', function () { tact(api().reconnect(c.tid)); });
    does('Restart its worker process', function () { tact(api().restart_worker(c.tid)); });
  }
  takeOwn();
  return items;
}

function showModal(opts) {
  $('modal-title').textContent = opts.title;
  var body = $('modal-body');
  body.textContent = '';
  if (opts.body) body.appendChild(opts.body);
  var ok = $('modal-confirm');
  ok.hidden = !opts.confirm;
  ok.textContent = opts.confirm || '';
  ok.className = opts.danger ? 'danger' : '';
  ok.disabled = false; // a flow may disable it again until something is typed
  // The optional third button: a flow's way onward ("+ partials…") beside the way out.
  // Clicking it navigates — it swaps the modal's content — so it never closes anything.
  var alt = $('modal-alt');
  alt.hidden = !opts.alt;
  alt.textContent = opts.alt || '';
  $('modal-cancel').textContent = opts.cancel || 'Cancel';
  modalOnConfirm = opts.onConfirm || null;
  modalOnAlt = opts.onAlt || null;
  modalOnClose = opts.onClose || null;
  $('modal-back').hidden = false;
  if (opts.confirm) ok.focus();
}

function closeModal() {
  $('modal-back').hidden = true;
  modalOnConfirm = null;
  modalOnAlt = null;
  // Runs on every way out — the button, Escape, a click on the backdrop — so a flow that
  // must notice the dismissal itself (What's new marking itself read) hears all of them.
  var fin = modalOnClose;
  modalOnClose = null;
  if (fin) fin();
}

function accountNameFlow(c) {
  // Names the *account* (login@server), not the terminal: the engine files it under the
  // account key, so the name follows a login to another terminal. Blank clears it.
  var account = c.login + (c.server ? '@' + c.server : '');
  var body = document.createElement('div');
  var note = document.createElement('p');
  note.className = 'muted';
  note.textContent = 'The name is for account ' + account + ' and follows it wherever it is '
    + 'logged in, on any terminal. Leave it blank to clear the name. Names are letters, '
    + 'digits, spaces, - or _ (up to 32).';
  body.appendChild(note);
  var field = document.createElement('div');
  field.className = 'field';
  var label = document.createElement('label');
  label.className = 'flabel';
  label.setAttribute('for', 'an-name');
  label.textContent = 'Account name';
  var input = document.createElement('input');
  input.id = 'an-name';
  input.autocomplete = 'off';
  input.maxLength = 32;
  input.placeholder = account;
  input.value = c.accountName || '';
  field.appendChild(label);
  field.appendChild(input);
  body.appendChild(field);
  showModal({
    title: c.accountName ? 'Rename ' + c.accountName : 'Name this account',
    body: body,
    confirm: 'Save the name',
    onConfirm: function () { tact(api().rename_account(c.tid, input.value)); }
  });
  input.focus();
  input.select();
}

function parkFlow(c) {
  // Parking strands open copies exactly as unassigning does — the terminal stops being
  // managed entirely — so it reuses the same stake and the same asking; only the role
  // and settings survive for the unhide.
  api().unassign_stake(c.tid).then(function (r) {
    if (!r.ok) { toast(r.message, 'bad'); return; }
    var stake = r.stake || [];
    if (!stake.length) { tact(api().hide_terminal(c.tid, null)); return; }

    var agreed = {};
    var total = 0;
    var body = document.createElement('div');
    var warn = document.createElement('p');
    warn.textContent = 'Hiding disconnects this terminal, so these copies stay open and '
      + 'stop being managed — nothing will close them with the master, move their stops, '
      + 'or mirror partials. They become yours to close by hand.';
    body.appendChild(warn);
    stake.forEach(function (s) {
      agreed[s.tid] = s.copies.map(function (cp) { return cp.masterTicket; });
      total += s.copies.length;
      s.copies.forEach(function (cp) {
        var line = document.createElement('div');
        line.className = 'modal-line mono';
        line.textContent = (cp.resting ? 'resting · ' : '') + cp.symbol
          + (cp.volume ? ' · ' + cp.volume + ' lots' : '')
          + (cp.slaveTicket ? ' · #' + cp.slaveTicket : '');
        body.appendChild(line);
      });
    });
    showModal({
      title: 'Hide ' + c.name + '?',
      body: body,
      confirm: 'Hide it — orphan ' + total + (total === 1 ? ' copy' : ' copies'),
      danger: true,
      onConfirm: function () { tact(api().hide_terminal(c.tid, agreed)); }
    });
  });
}

function unassignFlow(c) {
  // The engine says what unassigning strands; stranding anything has to be agreed to
  // first, exactly as in the TUI. Nothing at stake commits straight away.
  api().unassign_stake(c.tid).then(function (r) {
    if (!r.ok) { toast(r.message, 'bad'); return; }
    var stake = r.stake || [];
    if (!stake.length) { tact(api().unassign(c.tid, null)); return; }

    var agreed = {};
    var total = 0;
    var body = document.createElement('div');
    var warn = document.createElement('p');
    warn.textContent = 'These copies stay open and stop being managed — nothing will close '
      + 'them with the master, move their stops, or mirror partials. They become yours to '
      + 'close by hand.';
    body.appendChild(warn);
    stake.forEach(function (s) {
      agreed[s.tid] = s.copies.map(function (cp) { return cp.masterTicket; });
      total += s.copies.length;
      var h = document.createElement('div');
      h.className = 'modal-sub';
      h.textContent = s.name;
      body.appendChild(h);
      s.copies.forEach(function (cp) {
        var line = document.createElement('div');
        line.className = 'modal-line mono';
        line.textContent = (cp.resting ? 'resting · ' : '') + cp.symbol
          + (cp.volume ? ' · ' + cp.volume + ' lots' : '')
          + (cp.slaveTicket ? ' · #' + cp.slaveTicket : '');
        body.appendChild(line);
      });
    });
    showModal({
      title: 'Unassign ' + c.name + '?',
      body: body,
      confirm: 'Unassign — orphan ' + total + (total === 1 ? ' copy' : ' copies'),
      danger: true,
      onConfirm: function () { tact(api().unassign(c.tid, agreed)); }
    });
  });
}

function liveOverrideFlow(c, allow) {
  if (!allow) {
    // Putting the guard back on risks nothing; it needs no ceremony.
    tact(api().live_override(c.tid, false));
    return;
  }
  var body = document.createElement('div');
  var p1 = document.createElement('p');
  p1.textContent = 'This account is not a demo. With the override on, real orders with real '
    + 'money are sent to it whenever copying is live.';
  var p2 = document.createElement('p');
  p2.textContent = 'The override stays until you turn it off from this same menu.';
  body.appendChild(p1);
  body.appendChild(p2);
  showModal({
    title: 'Allow live trading on ' + c.name + '?',
    body: body,
    confirm: 'Allow live trading',
    danger: true,
    onConfirm: function () { tact(api().live_override(c.tid, true)); }
  });
}

function accountLoginFlow(c) {
  // The TUI's i flow: pick one of the accounts that have connected in this terminal; MT5
  // logs in with the password the terminal itself saved. The login can take a couple of
  // minutes (it starts the terminal), so the card narrates — "logging in…" — until the
  // promise lands in a toast.
  api().account_login_ask(c.tid).then(function (a) {
    if (!a.ok) { toast(a.why, 'bad'); return; }
    pickModal('Log ' + a.name + ' in to', a.accounts.map(function (acct) {
      // One account on one terminal at a time: a row another terminal holds is kept
      // visible — so the list is the whole truth — but greyed and refused with the why.
      // A row another CLOSED profile owns stays live instead: picking it asks to take
      // it. With the owner's window open it is held like any other — theirs to change.
      var sub = acct.now ? 'logged in now'
        : acct.usedBy ? 'in use by ' + acct.usedBy
        : acct.ownedBy ? 'owned by profile ‘' + acct.ownedBy + '’' + (acct.ownerOpen
          ? ' — open now: switch it there' : ' — picking it asks to take it')
        : '';
      return {
        label: acct.words,
        sub: sub || undefined,
        cls: (acct.now || acct.usedBy || acct.ownerOpen) ? 'pick-off' : '',
        fn: function () {
          if (acct.now) {
            toast(a.name + ' is already logged in to ' + acct.words, '');
            return;
          }
          if (acct.usedBy) {
            toast(acct.words + ' is in use by ' + acct.usedBy
              + ': an account is used on one terminal at a time', 'bad');
            return;
          }
          if (acct.ownedBy && acct.ownerOpen) {
            toast(acct.words + ' is owned by profile ‘' + acct.ownedBy + '’, whose '
              + 'window is open — switch it there, or close that window and take it '
              + 'over here', 'bad');
            return;
          }
          function go(take) {
            toast(a.name + ': logging in to ' + acct.words + '…', '');
            T.drawn = '';
            pollTerminals();
            tact(api().account_login(c.tid, acct.key, !!take));
          }
          if (acct.ownedBy) {
            confirmModal(
              'Take ' + acct.words + ' from profile ‘' + acct.ownedBy + '’?',
              'This account is owned by profile ‘' + acct.ownedBy + '’, whose window is '
              + 'closed, so nothing is interrupted now. Taking it makes it this '
              + 'profile’s and logs ' + a.name + ' into it; when that profile next '
              + 'opens, it will not reconnect to it, and any copies it left stay open '
              + 'there, unmanaged.',
              'Take the account', true,
              function () { go(true); }
            );
            return;
          }
          go(false);
        }
      };
    }));
  }, function () {
    toast('The engine did not answer; try again.', 'bad');
  });
}

function ctraderLoginFlow() {
  // The TUI's t flow: the Open API app's details, then the browser does the login and the
  // allowed accounts land under DETECTED. The bridge call blocks for as long as the person
  // takes in the browser, so the start and the outcome each get a toast; asking again
  // while one waits gives the waiting login up first (the bridge's own rule).
  api().ctrader_login_state().then(function (s) {
    var body = document.createElement('div');
    var p = document.createElement('p');
    p.textContent = 'Your browser opens on cTrader’s login. Tick the accounts the '
      + 'copier may use; they appear under DETECTED, and only ever as slaves.';
    body.appendChild(p);
    if (s.loggedIn) {
      var now = document.createElement('p');
      now.className = 'muted';
      now.textContent = 'Logged in now, with ' + s.accounts + ' account'
        + (s.accounts === 1 ? '' : 's') + '. Logging in again picks them afresh.';
      body.appendChild(now);
    }
    if (s.waiting) {
      var waiting = document.createElement('p');
      waiting.className = 'yellow';
      waiting.textContent = 'A login is already waiting in the browser. Logging in again '
        + 'gives it up.';
      body.appendChild(waiting);
    }
    var sub = document.createElement('p');
    sub.className = 'modal-sub';
    sub.textContent = 'The Open API app (openapi.ctrader.com):';
    body.appendChild(sub);

    function field(labelText, id, value, placeholder, password) {
      var wrap = document.createElement('div');
      wrap.className = 'field';
      var label = document.createElement('label');
      label.className = 'flabel';
      label.setAttribute('for', id);
      label.textContent = labelText;
      var input = document.createElement('input');
      input.id = id;
      input.className = 'mono';
      input.autocomplete = 'off';
      input.spellcheck = false;
      if (password) input.type = 'password';
      input.value = value || '';
      if (placeholder) input.placeholder = placeholder;
      wrap.appendChild(label);
      wrap.appendChild(input);
      body.appendChild(wrap);
      return input;
    }
    var idInput = field('Client id', 'ct-client-id', s.clientId);
    var secretInput = field('Secret', 'ct-secret', '',
      s.hasSecret ? 'unchanged — the saved secret is used' : '', true);
    var redirectInput = field('Redirect URI', 'ct-redirect', s.redirectUri);

    var note = document.createElement('p');
    note.className = 'muted small';
    note.textContent = 'The redirect URI must be exactly as registered with the app, on '
      + '127.0.0.1 or localhost. The id and secret are kept encrypted in ctrader.json, '
      + 'not in the config.';
    body.appendChild(note);
    var err = document.createElement('p');
    err.className = 'red small';
    body.appendChild(err);

    function go() {
      var clientId = idInput.value.trim();
      var secret = secretInput.value.trim();
      var redirect = redirectInput.value.trim();
      var problem = null;
      if (!clientId || !(secret || s.hasSecret)) {
        problem = 'The client id and the secret are both needed.';
      } else if (redirect.indexOf('http://127.0.0.1:') !== 0
        && redirect.indexOf('http://localhost:') !== 0) {
        problem = 'The redirect URI must be http://127.0.0.1:<port>/… or localhost.';
      }
      if (problem) {
        // The confirm closed the modal; the same body, values intact, comes back with
        // the problem under the fields.
        err.textContent = problem;
        showModal({ title: 'Log in to cTrader', body: body, confirm: 'Log in', onConfirm: go });
        return;
      }
      toast('Log in to cTrader in your browser…', '', 10000);
      api().ctrader_login(clientId, secret, redirect).then(function (r) {
        toast(r.message, r.ok ? 'ok' : 'bad', 9000);
        T.drawn = '';
        pollTerminals();
      }, function () {
        toast('The engine did not answer; try again.', 'bad');
      });
    }

    showModal({ title: 'Log in to cTrader', body: body, confirm: 'Log in', onConfirm: go });
    (s.clientId ? redirectInput : idInput).focus();
  }, function () {
    toast('The engine did not answer; try again.', 'bad');
  });
}

// --- the profiles dialog ---------------------------------------------------------------
// The TUI picker, behind the titlebar's profile pill. Every profile is its own window, so
// Open launches a new copier process on that profile; the single-instance lock in that
// process still has the last word. Rename and delete follow the model's own refusals
// (the default keeps its name and cannot be deleted; anything running, this window
// included, must close first).

function profilesFlow() {
  api().profiles_state().then(function (s) {
    var body = document.createElement('div');
    body.className = 'prof-list';
    s.profiles.forEach(function (p) {
      var row = document.createElement('div');
      row.className = 'prof-row';
      var left = document.createElement('div');
      left.className = 'prof-words';
      var name = document.createElement('div');
      name.className = 'prof-name';
      var nm = document.createElement('span');
      nm.textContent = p.name;
      name.appendChild(nm);
      if (p.current) name.appendChild(cardLine('pill blue', 'THIS WINDOW'));
      else if (p.running) name.appendChild(cardLine('pill yellow', 'RUNNING'));
      left.appendChild(name);
      var facts = [];
      facts.push(p.trading ? 'direct trading' : (p.master ? 'master ' + p.master : 'no master'));
      facts.push(p.slaves + ' slave' + (p.slaves === 1 ? '' : 's'));
      facts.push(p.lastOpened);
      if (p.running && !p.current) facts.push('pid ' + p.pid);
      left.appendChild(cardLine('prof-facts muted small', facts.join(' · ')));
      row.appendChild(left);

      var btns = document.createElement('div');
      btns.className = 'prof-btns';
      function btn(label, fn, danger) {
        var b = document.createElement('button');
        b.type = 'button';
        b.className = danger ? 'danger' : '';
        b.textContent = label;
        b.addEventListener('click', fn);
        btns.appendChild(b);
      }
      if (!p.current && !p.running) {
        btn('Open', function () {
          closeModal();
          api().profile_open(p.name).then(function (r) {
            toast(r.message, r.ok ? 'ok' : 'bad');
          }, function () {
            toast('The engine did not answer; try again.', 'bad');
          });
        });
      }
      if (!p.isDefault && !p.current && !p.running) {
        btn('Rename', function () { closeModal(); profileRenameFlow(p.name); });
        btn('Delete', function () { closeModal(); profileDeleteFlow(p.name); }, true);
      }
      row.appendChild(btns);
      body.appendChild(row);
    });

    var make = document.createElement('div');
    make.className = 'prof-new';
    var input = document.createElement('input');
    input.placeholder = 'new profile name';
    input.autocomplete = 'off';
    input.spellcheck = false;
    var go = document.createElement('button');
    go.type = 'button';
    go.textContent = 'Make it';
    function createIt() {
      var name = input.value.trim();
      if (!name) return;
      api().profile_create(name).then(function (r) {
        toast(r.message, r.ok ? 'ok' : 'bad');
        if (r.ok) { closeModal(); profilesFlow(); }
      }, function () {
        toast('The engine did not answer; try again.', 'bad');
      });
    }
    go.addEventListener('click', createIt);
    input.addEventListener('keydown', function (e) { if (e.key === 'Enter') createIt(); });
    make.appendChild(input);
    make.appendChild(go);
    body.appendChild(make);

    var note = document.createElement('p');
    note.className = 'muted small prof-note';
    note.textContent = 'Each profile is a whole copier of its own — config, accounts, '
      + 'guards and history — in its own window. Names are letters, digits, '
      + '- or _ (up to 32).';
    body.appendChild(note);

    showModal({ title: 'Profiles', body: body, cancel: 'Close' });
  }, function () {
    toast('The engine did not answer; try again.', 'bad');
  });
}

function profileRenameFlow(name) {
  var body = document.createElement('div');
  var field = document.createElement('div');
  field.className = 'field';
  var label = document.createElement('label');
  label.className = 'flabel';
  label.setAttribute('for', 'prof-rename');
  label.textContent = 'New name';
  var input = document.createElement('input');
  input.id = 'prof-rename';
  input.autocomplete = 'off';
  input.spellcheck = false;
  input.value = name;
  field.appendChild(label);
  field.appendChild(input);
  body.appendChild(field);
  showModal({
    title: 'Rename ' + name,
    body: body,
    confirm: 'Rename',
    onConfirm: function () {
      api().profile_rename(name, input.value).then(function (r) {
        toast(r.message, r.ok ? 'ok' : 'bad');
        profilesFlow();
      }, function () {
        toast('The engine did not answer; try again.', 'bad');
      });
    }
  });
  input.focus();
  input.select();
}

function profileDeleteFlow(name) {
  var body = document.createElement('div');
  var p = document.createElement('p');
  p.textContent = 'Everything ' + name + ' keeps goes with it: its config, accounts list, '
    + 'guards, history and logs. Broker accounts and their positions are '
    + 'untouched, but any copies it still tracked are orphaned.';
  body.appendChild(p);
  showModal({
    title: 'Delete ' + name + '?',
    body: body,
    confirm: 'Delete ' + name,
    danger: true,
    onConfirm: function () {
      api().profile_delete(name).then(function (r) {
        toast(r.message, r.ok ? 'ok' : 'bad');
        profilesFlow();
      }, function () {
        toast('The engine did not answer; try again.', 'bad');
      });
    }
  });
}

// --- the guards page -----------------------------------------------------------------------
// The TUI guards page's report, drawn as the design's table: one account at a time, its
// rules row by row, and everything the rules did. What a rule means is the engine's; this
// page only draws the report and edits guards.json through the bridge.
var G = {
  live: null,
  drawn: '',
  tid: '',          // the chip picked; '' lets the bridge pick the first slave
  selected: null,   // the selected rule's id
  form: null,       // { tid, type, ruleId, fields } while the rule form is open
  from: null        // { tid, name } when a terminal page's guard line led here: the way back
};

var pollGuards = statePoll('guards', 1000, function () {
  return api().guards_state(G.tid);
}, G, function () { renderGuards(); });

function gact(promise) {
  pageAct(promise, G, pollGuards);
}

function gx() {
  // Which page is driving the guard flows right now: the Guards page's own state, or
  // the terminal detail page's Account tab, acting on ITS terminal and refreshing ITS
  // poll. Each flow captures this once at its top, so an open modal never changes
  // horses mid-flight.
  if (S.page === 'tdetail' && AH.live && AH.live.guards) {
    return { tid: D.tid, live: AH.live.guards, act: aact };
  }
  return { tid: G.tid, live: G.live, act: gact };
}

function renderGuards() {
  var live = G.live;
  if (!live) return;
  // The way back, when a terminal page's guard line led here. Outside the drawn-key
  // gate: it changes with navigation, not with the state the key watches.
  var back = $('guard-back');
  back.hidden = !G.from;
  if (G.from) back.textContent = '← ' + (G.from.name || 'its terminal') + ' — its page';
  var key = JSON.stringify(live) + '|' + G.selected;
  if (key === G.drawn) return;
  G.drawn = key;

  var none = !live.accounts.length;
  $('guard-none').hidden = !none;
  $('guard-panel').hidden = none;
  $('guard-actions-panel').hidden = none;
  $('guard-pick').hidden = none;
  if (none) return;
  G.tid = live.selected;
  renderGuardPickBtn(live);
  // The open menu is the person's: rebuilding it under their search would fight them.
  // It is rebuilt fresh each time it opens.

  var initial = $('g-initial');
  if (document.activeElement !== initial) {
    initial.value = live.initialBalance === null || live.initialBalance === undefined
      ? '' : String(live.initialBalance);
  }
  initial.disabled = !live.hasAccount || !!live.ownedBy;
  $('g-all').checked = !!live.enabled;
  var notes = [];
  if (live.ownedBy) {
    notes.push('owned by profile ‘' + live.ownedBy + '’ — read-only here: '
      + 'its rules can be read, not changed');
  }
  if (!live.hasAccount) {
    notes.push("this terminal's account is not known yet: connect it once, then its rules can be set");
  } else {
    if (!live.enabled) notes.push('ALL OFF — every rule is ignored until All on is ticked again');
    if (!live.isSlave) {
      notes.push('not copying as a slave yet — the rules stay with the account and act from '
        + 'its first copied trade');
    }
  }
  $('guard-note').textContent = notes.join(' · ');

  // The rules, each row selectable; the footer buttons act on the selection.
  if (G.selected && !live.rules.some(function (r) { return r.id === G.selected; })) G.selected = null;
  var rows = $('guard-rows');
  rows.textContent = '';
  live.rules.forEach(function (r) { rows.appendChild(guardRow(r)); });
  $('guard-empty').hidden = live.rules.length > 0;
  var picked = live.rules.filter(function (r) { return r.id === G.selected; })[0] || null;
  var readOnly = !!live.ownedBy;
  $('g-add').disabled = readOnly;
  $('g-all').disabled = readOnly;
  $('g-change').disabled = !picked || readOnly;
  $('g-toggle').disabled = !picked || readOnly;
  $('g-remove').disabled = !picked || readOnly;
  $('g-toggle').textContent = picked && !picked.enabled ? 'Rule on' : picked ? 'Rule off' : 'Rule on/off';
  $('g-clear').hidden = !(picked && picked.latched);
  $('g-clear').disabled = !(picked && picked.latched);

  var acts = $('guard-actions');
  acts.textContent = '';
  live.actions.forEach(function (a) {
    var line = document.createElement('div');
    line.className = 'gact-line';
    line.appendChild(cardLine('gact-when', a.when));
    line.appendChild(cardLine('gact-rule', a.rule));
    if (a.trade) line.appendChild(cardLine('gact-trade', a.trade));
    line.appendChild(cardLine('gact-act ' + actionTone(a.action), a.action.toUpperCase()));
    if (a.detail) line.appendChild(cardLine('gact-detail', a.detail));
    acts.appendChild(line);
  });
  $('guard-actions-empty').hidden = live.actions.length > 0;
}

// --- the account picker: one dropdown, searchable, slaves apart from the rest --------------
function renderGuardPickBtn(live) {
  var sel = null;
  live.accounts.forEach(function (a) { if (a.tid === live.selected) sel = a; });
  var btn = $('guard-pick-btn');
  btn.textContent = '';
  if (sel) {
    btn.appendChild(cardLine('gp-name', sel.name));
    var sub = (sel.login ? String(sel.login) : '') + (sel.server ? ' · ' + sel.server : '');
    if (sub) btn.appendChild(cardLine('gp-sub mono muted', sub));
    if (sel.holding) btn.appendChild(cardLine('chip-flag red', 'HELD'));
    if (!sel.slave) btn.appendChild(cardLine('chip-flag quiet', 'not a slave'));
  } else {
    btn.appendChild(cardLine('gp-name muted', 'pick an account…'));
  }
  var chev = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  chev.setAttribute('width', '14');
  chev.setAttribute('height', '14');
  chev.setAttribute('viewBox', '0 0 24 24');
  chev.setAttribute('aria-hidden', 'true');
  chev.innerHTML = '<path d="M6 9l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"></path>';
  chev.classList.add('gp-chev');
  btn.appendChild(chev);
}

function guardPickMatches(query) {
  var accounts = G.live ? G.live.accounts : [];
  var terms = query.toLowerCase().split(/\s+/).filter(function (t) { return t; });
  return accounts.filter(function (a) {
    var hay = (a.name + ' ' + (a.login || '') + ' ' + (a.server || '')).toLowerCase();
    return terms.every(function (t) { return hay.indexOf(t) >= 0; });
  });
}

function buildGuardPickList() {
  var list = $('guard-pick-list');
  list.textContent = '';
  var found = guardPickMatches($('guard-pick-search').value);
  [['SLAVES — guarded as they copy', true],
   ['NOT A SLAVE — rules wait for the first copied trade', false]].forEach(function (group) {
    var mine = found.filter(function (a) { return a.slave === group[1]; });
    if (!mine.length) return;
    list.appendChild(cardLine('pick-head', group[0]));
    mine.forEach(function (a) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'pick-item gp-item' + (a.tid === G.tid ? ' current' : '');
      b.setAttribute('role', 'option');
      var top = document.createElement('span');
      top.className = 'gp-item-top';
      top.appendChild(cardLine('pick-label', a.name));
      if (a.holding) top.appendChild(cardLine('chip-flag red', 'HELD'));
      else if (a.worst === 'near') top.appendChild(cardLine('chip-flag yellow', 'NEAR'));
      top.appendChild(cardLine('gp-item-rules muted',
        a.rules ? a.rules + ' rule' + (a.rules === 1 ? '' : 's') : 'no rules'));
      b.appendChild(top);
      var sub = (a.login ? String(a.login) : 'account not known yet')
        + (a.server ? ' · ' + a.server : '');
      b.appendChild(cardLine('pick-sub mono muted', sub));
      b.addEventListener('click', function () {
        closeDropdowns();
        if (a.tid === G.tid) return;
        G.tid = a.tid;
        G.selected = null;
        G.drawn = '';
        pollGuards();
      });
      list.appendChild(b);
    });
  });
  if (!list.childNodes.length) {
    list.appendChild(cardLine('muted gp-none', 'nothing matches that search'));
  }
}

function actionTone(action) {
  if (action === 'declined' || action === 'stopped new trades' || action === 'closed'
    || action === 'cancelled') return 'red';
  if (action === 'let new trades through') return 'blue';
  return 'yellow';
}

function guardRow(r) {
  var row = document.createElement('div');
  row.setAttribute('role', 'row');
  row.className = 'grule' + (r.id === G.selected ? ' selected' : '')
    + (r.latched ? ' latched' : '') + (r.enabled ? '' : ' off');

  var title = document.createElement('span');
  title.setAttribute('role', 'cell');
  title.className = 'grule-title';
  title.textContent = r.title;
  if (!r.enabled) title.appendChild(cardLine('cell-sub muted', 'off'));
  else if (r.latched) title.appendChild(cardLine('pill red', 'HELD'));
  row.appendChild(title);

  var limit = document.createElement('span');
  limit.setAttribute('role', 'cell');
  limit.className = 'mono grule-limit';
  limit.textContent = r.limitText || '—';
  if (r.basis) limit.appendChild(cardLine('cell-sub muted', r.basis));
  row.appendChild(limit);

  row.appendChild(guardUsedCell(r));

  var breach = document.createElement('span');
  breach.setAttribute('role', 'cell');
  breach.textContent = r.onBreach || '—';
  if (r.actAt !== null && r.actAt !== undefined) {
    breach.appendChild(cardLine('cell-sub muted', 'at ' + Math.round(r.actAt * 100) + '% of it'));
  }
  row.appendChild(breach);

  var last = document.createElement('span');
  last.setAttribute('role', 'cell');
  last.className = 'grule-last';
  if (r.last) {
    var head = document.createElement('span');
    head.className = 'cell-line';
    head.appendChild(cardLine('muted', r.last.when + (r.last.ticket ? ' ' + r.last.ticket : '')));
    head.appendChild(cardLine('gact-act ' + actionTone(r.last.action), r.last.action));
    last.appendChild(head);
    if (r.last.detail) last.appendChild(cardLine('cell-sub muted', r.last.detail));
    if (r.latched) {
      var clear = document.createElement('button');
      clear.type = 'button';
      clear.className = 'row-btn';
      clear.textContent = 'Clear';
      clear.addEventListener('click', function (ev) {
        ev.stopPropagation();
        clearLatchFlow(r);
      });
      last.appendChild(clear);
    }
  } else {
    last.appendChild(cardLine('muted', 'nothing yet'));
  }
  row.appendChild(last);

  row.addEventListener('click', function () {
    G.selected = r.id === G.selected ? null : r.id;
    G.drawn = '';
    renderGuards();
  });
  row.addEventListener('dblclick', function () { openRuleForm(r.type, r.id); });
  return row;
}

function guardUsedCell(r) {
  var cell = document.createElement('span');
  cell.setAttribute('role', 'cell');
  cell.className = 'grule-used';
  var u = r.used;
  if (u.kind === 'latched') {
    cell.appendChild(cardLine('gused-hold red', 'NO NEW TRADES'));
    cell.appendChild(cardLine('cell-sub red', u.note + ' · Clear releases it'));
    return cell;
  }
  if (u.kind === 'off') {
    cell.appendChild(cardLine('muted', 'off'));
    return cell;
  }
  if (u.kind === 'text') {
    cell.appendChild(cardLine(u.tone || 'muted', u.text || '—'));
    return cell;
  }
  var line = document.createElement('span');
  line.className = 'gused-row';
  var track = document.createElement('span');
  track.className = 'gbar';
  var fill = document.createElement('span');
  fill.className = 'gbar-fill ' + r.tone;
  fill.style.width = Math.min(100, Math.round(u.fraction * 100)) + '%';
  track.appendChild(fill);
  if (r.actAt !== null && r.actAt !== undefined) {
    var tick = document.createElement('span');
    tick.className = 'gbar-tick';
    tick.style.left = Math.min(100, Math.round(r.actAt * 100)) + '%';
    track.appendChild(tick);
  }
  line.appendChild(track);
  line.appendChild(cardLine('mono ' + (r.tone === 'blue' ? 'muted' : r.tone),
    Math.round(u.fraction * 100) + '%'));
  if (u.holdsBack) line.appendChild(cardLine('gused-hold red', 'NO NEW TRADES'));
  cell.appendChild(line);
  if (u.moneyLine) cell.appendChild(cardLine('cell-sub muted mono', u.moneyLine));
  return cell;
}

// --- guards: asking and editing -------------------------------------------------------------
function pickModal(title, options, search) {
  // A list to pick from: each option {label, sub, fn} is a row; a bare {label} heads the
  // rows after it; picking closes the modal. With `search` (the placeholder words) a box
  // above the list narrows it as typed — every word must appear in a row's label or sub,
  // a head stays only while something under it matches, and Enter picks the first match.
  var body = document.createElement('div');
  var input = null;
  if (search) {
    input = document.createElement('input');
    input.className = 'pick-search';
    input.placeholder = search;
    input.autocomplete = 'off';
    input.spellcheck = false;
    body.appendChild(input);
  }
  var list = document.createElement('div');
  list.className = 'pick-list';
  body.appendChild(list);
  function build() {
    list.textContent = '';
    var terms = (input ? input.value : '').toLowerCase().split(/\s+/)
      .filter(function (t) { return t; });
    var head = null;
    options.forEach(function (o) {
      if (!o.fn) {
        head = o;
        return;
      }
      var hay = (o.label + ' ' + (o.sub || '')).toLowerCase();
      if (!terms.every(function (t) { return hay.indexOf(t) >= 0; })) return;
      if (head) {
        list.appendChild(cardLine('pick-head', head.label));
        head = null;
      }
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'pick-item' + (o.cls ? ' ' + o.cls : '');
      b.appendChild(cardLine('pick-label', o.label));
      if (o.sub) b.appendChild(cardLine('pick-sub muted', o.sub));
      b.addEventListener('click', function () {
        closeModal();
        o.fn();
      });
      list.appendChild(b);
    });
    if (!list.childNodes.length) {
      list.appendChild(cardLine('muted gp-none', 'nothing matches that search'));
    }
  }
  build();
  if (input) {
    input.addEventListener('input', build);
    input.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') {
        var first = list.querySelector('.pick-item');
        if (first) first.click();
      }
    });
  }
  showModal({ title: title, body: body, confirm: '' });
  if (input) input.focus();
}

function confirmModal(title, said, go, danger, fn) {
  var body = document.createElement('div');
  var p = document.createElement('p');
  p.textContent = said;
  body.appendChild(p);
  showModal({ title: title, body: body, confirm: go, danger: danger, onConfirm: fn });
}

function addRuleFlow() {
  var live = gx().live;
  if (!live || !live.hasAccount) {
    toast("this terminal's account is not known yet: connect it once", 'bad');
    return;
  }
  var options = [];
  [['THE ACCOUNT', false], ['EACH NEW TRADE', true]].forEach(function (group) {
    options.push({ label: group[0] });
    live.ruleTypes.forEach(function (t) {
      if (t.perTrade !== group[1]) return;
      options.push({
        label: t.title,
        sub: t.blurb,
        fn: function () { openRuleForm(t.type, null); }
      });
    });
  });
  pickModal('Add a rule', options, 'search the rules and what they do…');
}

function templatesFlow() {
  var live = gx().live;
  if (!live || !live.hasAccount) {
    toast("this terminal's account is not known yet: connect it once", 'bad');
    return;
  }
  var options = [];
  if (live.rules.length) {
    options.push({
      label: 'Save these rules as a template',
      sub: live.rules.length + ' rule' + (live.rules.length === 1 ? '' : 's') + ' as they stand',
      fn: saveTemplateFlow
    });
  }
  if (live.templates.length) {
    options.push({ label: 'APPLY' });
    live.templates.forEach(function (t) {
      options.push({
        label: 'Apply ' + t.name,
        sub: t.rules + ' rule' + (t.rules === 1 ? '' : 's'),
        fn: function () { replaceRulesFlow({ template: t.name }, 'template ' + t.name, t.rules); }
      });
    });
    options.push({ label: 'DELETE' });
    live.templates.forEach(function (t) {
      options.push({
        label: 'Delete ' + t.name,
        sub: 'for every account and profile',
        cls: 'pick-danger',
        fn: function () { deleteTemplateFlow(t); }
      });
    });
  }
  if (!options.length) {
    toast('no templates yet: add rules, then save them as one', 'bad');
    return;
  }
  pickModal('Templates', options);
}

function deleteTemplateFlow(t) {
  confirmModal(
    'Delete template ' + t.name + '?',
    'The template and its ' + t.rules + ' saved rule' + (t.rules === 1 ? '' : 's')
      + ' are removed for every account and profile. Rules an account already took from it stay.',
    'Delete template', true,
    function () { gx().act(api().guard_delete_template(t.name)); }
  );
}

function saveTemplateFlow() {
  var cx = gx();
  var body = document.createElement('div');
  var field = document.createElement('div');
  field.className = 'field';
  var label = document.createElement('label');
  label.className = 'flabel';
  label.setAttribute('for', 'gt-name');
  label.textContent = 'Template name';
  var input = document.createElement('input');
  input.id = 'gt-name';
  input.autocomplete = 'off';
  field.appendChild(label);
  field.appendChild(input);
  body.appendChild(field);
  showModal({
    title: 'Save as a template',
    body: body,
    confirm: 'Save template',
    onConfirm: function () {
      var name = input.value.trim();
      var have = null;
      (cx.live ? cx.live.templates : []).forEach(function (t) {
        if (t.name === name) have = t;
      });
      if (!have) {
        cx.act(api().guard_save_template(cx.tid, name));
        return;
      }
      // The name is taken: replacing is allowed, but asked about, like replacing rules is.
      confirmModal(
        'Replace template ' + name + '?',
        'Its saved ' + have.rules + ' rule' + (have.rules === 1 ? '' : 's') + ' are replaced by '
          + "this account's " + cx.live.rules.length + ' as they stand.',
        'Replace template', true,
        function () { cx.act(api().guard_save_template(cx.tid, name)); }
      );
    }
  });
  input.focus();
}

function copyFromFlow() {
  var live = gx().live;
  if (!live || !live.hasAccount) {
    toast("this terminal's account is not known yet: connect it once", 'bad');
    return;
  }
  if (!live.copyFrom.length) {
    toast('no other slave has guards to copy yet', 'bad');
    return;
  }
  pickModal('Copy rules from', live.copyFrom.map(function (o) {
    return {
      label: o.name,
      sub: o.rules + ' rule' + (o.rules === 1 ? '' : 's'),
      fn: function () { replaceRulesFlow({ account: o.key, name: o.name }, o.name, o.rules); }
    };
  }));
}

function replaceRulesFlow(source, said, count) {
  var cx = gx();
  var have = cx.live ? cx.live.rules.length : 0;
  if (!have) {
    cx.act(api().guard_apply_rules(cx.tid, source));
    return;
  }
  confirmModal(
    'Replace ' + have + ' rule' + (have === 1 ? '' : 's') + '?',
    "This account's rules are replaced by the " + count + ' from ' + said
    + '. Its initial balance is kept.',
    'Replace them', true,
    function () { cx.act(api().guard_apply_rules(cx.tid, source)); }
  );
}

function clearLatchFlow(r) {
  var cx = gx();
  confirmModal(
    "Clear " + r.title + "'s breach?",
    'The slave may take new trades again as soon as the rule is back under the point it '
    + 'acts at. Clear it only if the firm has reset this account, or the breach was a mistake.',
    'Clear it', true,
    function () { cx.act(api().guard_clear_latch(cx.tid, r.id)); }
  );
}

function removeRuleFlow(r) {
  var cx = gx();
  confirmModal(
    'Remove ' + r.title + '?',
    'The rule and how it is set are forgotten.',
    'Remove it', true,
    function () { cx.act(api().guard_remove_rule(cx.tid, r.id)); }
  );
}

// The rule form, built from the parameters the rule declares -- a new rule needs nothing
// here. The engine checks values and words the sentence; the form only asks.
function openRuleForm(type, ruleId, preset) {
  var cx = gx();
  api().guard_form(cx.tid, type, ruleId).then(function (f) {
    if (!f.ok) { toast(f.message, 'bad'); return; }
    var body = document.createElement('div');
    body.className = 'gform';
    var inputs = {};

    if (f.catalog) {
      // The rule reads the shared symbol catalog, so the form says where that is edited
      // before the fields, not only in the sentence below the fold.
      var catNote = document.createElement('div');
      catNote.className = 'field-note muted gform-catnote';
      catNote.appendChild(document.createTextNode(
        'Which symbol is in which class comes from the shared symbol catalog — '));
      var catLink = document.createElement('button');
      catLink.type = 'button';
      catLink.className = 'linklike';
      catLink.textContent = 'edit it on Settings';
      catLink.addEventListener('click', function () {
        // Remember the form as it stands, so the catalog card can offer the way back and
        // the reopened form holds what was already typed.
        var held = {
          tid: cx.tid, type: type, ruleId: ruleId, title: f.title,
          values: collect(), enabled: tick.checked
        };
        closeModal();
        showPage('settings'); // clears RET, so it is set after
        RET = held;
        updateCatBack();
        var card = document.querySelector('#page-settings section[aria-label="Symbol catalog"]');
        if (card) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
      });
      catNote.appendChild(catLink);
      catNote.appendChild(document.createTextNode('.'));
      body.appendChild(catNote);
    }

    f.fields.forEach(function (field) {
      // Coming back from the catalog link, the form resumes with what was typed.
      if (preset && preset.values && preset.values[field.name] !== undefined) {
        field.value = String(preset.values[field.name]);
      }
      var wrap = document.createElement('div');
      wrap.className = 'field gform-field';
      wrap.dataset.name = field.name;
      var label = document.createElement('label');
      label.className = 'flabel';
      label.textContent = field.label;
      wrap.appendChild(label);
      var line = document.createElement('div');
      line.className = 'gform-line';
      if (field.kind === 'choice') {
        var dd = makeChoiceDropdown(field, function () { formChanged(); });
        inputs[field.name] = dd.value;
        line.appendChild(dd.el);
      } else {
        var input = document.createElement('input');
        input.value = field.value;
        input.autocomplete = 'off';
        if (field.kind === 'number') input.inputMode = 'decimal';
        input.addEventListener('input', function () { formChanged(); });
        inputs[field.name] = function () { return input.value; };
        line.appendChild(input);
      }
      if (field.after) line.appendChild(cardLine('muted small', field.after));
      wrap.appendChild(line);
      if (field.hint) wrap.appendChild(cardLine('field-note muted', field.hint));
      wrap.appendChild(cardLine('field-note red gform-err', ''));
      body.appendChild(wrap);
    });

    var tickWrap = document.createElement('div');
    tickWrap.className = 'tick-wrap';
    var tick = document.createElement('input');
    tick.type = 'checkbox';
    tick.id = 'gf-enabled';
    tick.checked = preset ? !!preset.enabled : f.enabled;
    var tickLabel = document.createElement('label');
    tickLabel.className = 'flabel';
    tickLabel.setAttribute('for', 'gf-enabled');
    tickLabel.textContent = 'this rule is switched on';
    tickWrap.appendChild(tick);
    tickWrap.appendChild(tickLabel);
    body.appendChild(tickWrap);

    var sentence = document.createElement('div');
    sentence.className = 'gform-sentence';
    sentence.appendChild(cardLine('flabel', 'READS AS'));
    var sentenceBody = cardLine('gform-reads', '');
    sentence.appendChild(sentenceBody);
    body.appendChild(sentence);

    function collect() {
      var out = {};
      Object.keys(inputs).forEach(function (name) { out[name] = inputs[name](); });
      return out;
    }

    function showParts() {
      f.fields.forEach(function (field) {
        if (!field.onlyIf) return;
        var wrap = body.querySelector('.gform-field[data-name="' + field.name + '"]');
        wrap.hidden = collect()[field.onlyIf[0]] !== field.onlyIf[1];
      });
    }

    var checkTimer = null;
    function formChanged() {
      showParts();
      clearTimeout(checkTimer);
      checkTimer = setTimeout(function () {
        api().guard_check(cx.tid, type, collect()).then(function (r) {
          f.fields.forEach(function (field) {
            var wrap = body.querySelector('.gform-field[data-name="' + field.name + '"]');
            wrap.querySelector('.gform-err').textContent = r.errors[field.name] || '';
          });
          sentenceBody.textContent = r.sentence
            || (Object.keys(r.errors).length ? 'Correct the values above to read the rule.' : '');
        });
      }, 250);
    }

    showModal({
      title: (ruleId ? 'Change ' : 'Add ') + f.title,
      body: body,
      confirm: 'Save',
      onConfirm: function () {
        cx.act(api().guard_save_rule(cx.tid, type, ruleId, collect(), tick.checked));
      }
    });
    showParts();
    formChanged();
  });
}

function makeChoiceDropdown(field, onChange) {
  var root = document.createElement('div');
  root.className = 'dd gform-dd';
  var current = field.value;
  var btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'dd-btn';
  btn.setAttribute('aria-haspopup', 'listbox');
  function wordsFor(v) {
    var hit = field.choices.filter(function (c) { return c[0] === v; })[0];
    return hit ? hit[1] : v;
  }
  btn.textContent = wordsFor(current);
  var menu = document.createElement('div');
  menu.className = 'dd-menu';
  menu.setAttribute('role', 'listbox');
  menu.hidden = true;
  field.choices.forEach(function (c) {
    var opt = document.createElement('button');
    opt.type = 'button';
    opt.setAttribute('role', 'option');
    opt.textContent = c[1];
    opt.addEventListener('click', function (ev) {
      ev.stopPropagation();
      current = c[0];
      btn.textContent = c[1];
      menu.hidden = true;
      onChange();
    });
    menu.appendChild(opt);
  });
  btn.addEventListener('click', function (ev) {
    ev.stopPropagation();
    var opening = menu.hidden;
    closeDropdowns();
    menu.hidden = !opening;
  });
  root.appendChild(btn);
  root.appendChild(menu);
  return { el: root, value: function () { return current; } };
}

// --- the prop accounts page ------------------------------------------------------------
// A read-only roll-up by company of the accounts declared prop on their own Account
// tabs. No flows live here: every row links through to where the facts are set.
var PA = { live: null, drawn: '' };

function phaseWord(p) {
  // The one spelling of the evaluation ladder: 1-3 are phases, 4 is funded.
  return p >= 4 ? 'funded' : 'phase ' + p;
}

function phaseChoices() {
  return [['1', 'Phase 1'], ['2', 'Phase 2'], ['3', 'Phase 3'], ['4', 'Funded']];
}

var pollProp = statePoll('prop', 1000, function () {
  return api().prop_state();
}, PA, function () { renderProp(); });

function renderProp() {
  var live = PA.live;
  if (!live) return;
  var key = JSON.stringify(live);
  if (key === PA.drawn) return;
  PA.drawn = key;
  $('prop-count').textContent = live.count
    ? live.count + ' prop account' + (live.count === 1 ? '' : 's') + ' · '
      + live.companies.length + (live.companies.length === 1 ? ' company' : ' companies')
    : '';
  var list = $('prop-list');
  list.textContent = '';
  live.companies.forEach(function (g) { list.appendChild(companyCard(g)); });
  $('prop-empty').hidden = !!live.count;
  $('prop-note').hidden = !live.count;
}

function companyCard(g) {
  var card = document.createElement('div');
  card.className = 'prop-card';
  var head = document.createElement('div');
  head.className = 'prop-head';
  var name = document.createElement('span');
  name.className = 'prop-name';
  name.textContent = g.company || 'no company entered';
  head.appendChild(name);
  var sub = document.createElement('span');
  sub.className = 'muted small';
  var bits = [g.rows.length + ' account' + (g.rows.length === 1 ? '' : 's')];
  if (g.atRisk) bits.push(money(g.atRisk) + ' at risk');
  var order = Object.keys(g.phases).sort().reverse();
  bits.push(order.map(function (p) {
    return g.phases[p] + ' ' + phaseWord(parseInt(p, 10));
  }).join(', '));
  sub.textContent = bits.join(' · ');
  head.appendChild(sub);
  card.appendChild(head);
  var rows = document.createElement('div');
  rows.className = 'prop-chain';
  g.rows.forEach(function (r) { rows.appendChild(propRow(r)); });
  card.appendChild(rows);
  return card;
}

function propRow(r) {
  var row = document.createElement('div');
  row.className = 'prop-stage';
  var tag = document.createElement('span');
  tag.className = 'prop-stage-tag ' + (r.phase >= 4 ? 'green' : '');
  tag.textContent = phaseWord(r.phase).toUpperCase();
  row.appendChild(tag);
  if (r.tid) {
    // The row's one action: through to the account's own page, where everything
    // shown here is set.
    var link = document.createElement('button');
    link.type = 'button';
    link.className = 'prop-row-link';
    link.textContent = r.name;
    if (r.name !== r.key) link.dataset.tip = r.key;
    link.addEventListener('click', function () { openTerminalDetail(r.tid, 'account'); });
    row.appendChild(link);
  } else {
    var who = document.createElement('span');
    who.className = 'prop-stage-name';
    who.textContent = r.name;
    if (r.name !== r.key) who.dataset.tip = r.key;
    row.appendChild(who);
  }
  if (r.feePaid) {
    var fee = document.createElement('span');
    fee.className = 'muted small';
    fee.textContent = money(r.feePaid) + ' fee';
    row.appendChild(fee);
  }
  if (r.bin) {
    row.appendChild(pill('BIN ‘' + r.bin.toUpperCase() + '’', r.binLive ? 'green' : 'muted'));
  } else if (r.pool) {
    var flagged = document.createElement('span');
    flagged.className = 'muted small';
    flagged.textContent = 'flagged for the rotation';
    row.appendChild(flagged);
  }
  if (r.idleDays !== null && r.idleDays !== undefined) {
    if (r.idleTier) {
      row.appendChild(pill(
        (r.idleFill === false ? 'NO FILL ' : 'IDLE ') + r.idleDays + 'D', r.idleTier));
    } else {
      var ago = document.createElement('span');
      ago.className = 'muted small';
      // An account that has never filled still has a clock — the firm's inactivity
      // timer started at purchase — counted from when the copier first saw it.
      ago.textContent = r.idleFill === false
        ? (r.idleDays === 0 ? 'no fill yet' : 'no fill yet · ' + r.idleDays + 'd')
        : (r.idleDays === 0 ? 'traded today' : 'last fill ' + r.idleDays + 'd ago');
      row.appendChild(ago);
    }
  }
  if (r.lineage.length) {
    var trail = document.createElement('span');
    trail.className = 'muted small';
    trail.textContent = r.lineage.map(function (p) {
      return '← ' + p.login + (p.phase ? ', ' + phaseWord(p.phase) : '') + ', closed';
    }).join(' ');
    row.appendChild(trail);
  }
  return row;
}

// --- the rotation page -----------------------------------------------------------------------
// Slave accounts in bins, one bin live at a time. The store is machine-wide (shared.db);
// the engine gates resting bins' slaves itself, so this page only arranges and activates.
var BN = { live: null, drawn: '' };

var pollBins = statePoll('bins', 1000, function () {
  return api().bins_state();
}, BN, function () { renderBins(); });

function bact(promise) {
  pageAct(promise, BN, pollBins);
}

function renderBins() {
  var live = BN.live;
  if (!live) return;
  var key = JSON.stringify(live);
  if (key === BN.drawn) return;
  BN.drawn = key;
  var rot = live.rotation;
  var status = $('bins-status');
  if (rot.waking) {
    status.className = 'small yellow';
    status.textContent = rot.wakingName + ' is waking — its terminals are starting, and it '
      + 'goes live when they connect; the whole wheel rests until then';
  } else if (rot.active && rot.retired) {
    status.className = 'small red';
    status.textContent = rot.activeName + ' STOPPED'
      + (rot.retiredPl !== null && rot.retiredPl !== undefined
        ? ' at ' + (rot.retiredPl * 100).toFixed(1) + '%' : '')
      + ' — the wheel rests; the next activation is '
      + (rot.eligibleInH > 0 ? 'eligible in ~' + Math.ceil(rot.eligibleInH) + ' h' : 'eligible now');
  } else if (rot.active) {
    status.className = 'small' + (rot.due && !rot.auto ? ' yellow' : ' muted');
    status.textContent = rot.activeName + ' is live — day ' + rot.day + ' of ' + rot.periodDays
      + (rot.due
        ? (rot.auto
          ? ' · the period is up: handing over by itself at the next flat moment'
          : ' · the period is up: hand over at a flat moment')
        : '');
    if ((live.order || []).length) {
      var nxt = live.order[0];
      status.textContent += ' · next up: ' + nxt.name
        + (nxt.idle !== null && nxt.idle !== undefined && nxt.idle >= 0
          ? ' (most idle ' + nxt.idle + 'd)' : '');
    }
  } else {
    status.className = 'small muted';
    status.textContent = live.bins.length
      ? 'rotation off — every slave trades by its own settings; activate a bin to start the wheel'
      : '';
  }
  $('bins-period').textContent = 'Period: ' + rot.periodDays + ' days'
    + (rot.auto ? ' · auto' : '');
  $('bins-breakers').textContent = rot.stopPct > 0
    ? 'Stop: −' + rot.stopPct + '% · ' + rot.cooldownDays + 'd'
    : 'Stop: off';
  $('bins-stop').hidden = !rot.active;
  var warn = $('bins-warnings');
  warn.textContent = '';
  (live.warnings || []).forEach(function (w) {
    var line = document.createElement('div');
    line.className = 'yellow';
    line.textContent = '⚠ ' + w;
    warn.appendChild(line);
  });
  warn.hidden = !(live.warnings || []).length;
  renderBinsProposal(live);
  renderBinsJoins(live);
  var list = $('bins-list');
  list.textContent = '';
  live.bins.forEach(function (b) { list.appendChild(binCard(b, rot)); });
  $('bins-setup').hidden = !!live.bins.length;
  $('bins-empty').hidden = !!live.bins.length;
  $('bins-note').hidden = !live.bins.length;
}

function binCard(b, rot) {
  var card = document.createElement('div');
  card.className = 'prop-card' + (b.active ? ' bin-live' : '');

  var asleepN = b.members.filter(function (m) { return m.dormant; }).length;
  var head = document.createElement('div');
  head.className = 'prop-head';
  var name = document.createElement('span');
  name.className = 'prop-name';
  name.textContent = b.name;
  head.appendChild(name);
  if (rot.waking === b.id) head.appendChild(pill('WAKING', 'yellow'));
  else if (b.active && rot.retired) head.appendChild(pill('STOPPED', 'red'));
  else if (b.active) head.appendChild(pill('LIVE', 'green'));
  else if (rot.active && asleepN && asleepN === b.members.length) {
    head.appendChild(pill('ASLEEP', 'muted'));
  } else if (rot.active && b.held) head.appendChild(pill('HELD AWAKE', 'blue'));
  else if (rot.active) head.appendChild(pill('RESTING', 'muted'));
  if (b.posture === 'conservative') head.appendChild(pill('CONSERVATIVE', 'blue'));
  var sub = document.createElement('span');
  sub.className = 'muted small';
  var bits = [b.members.length + ' account' + (b.members.length === 1 ? '' : 's')];
  if (b.maxIdle !== null && b.maxIdle !== undefined) bits.push('most idle ' + b.maxIdle + 'd');
  if (b.periodPl !== null && b.periodPl !== undefined) {
    bits.push('period ' + (b.periodPl >= 0 ? '+' : '') + (b.periodPl * 100).toFixed(1) + '%');
  }
  sub.textContent = bits.join(' · ');
  head.appendChild(sub);
  var space = document.createElement('span');
  space.className = 'toolbar-space';
  head.appendChild(space);

  function btn(label, cls, fn) {
    var el = document.createElement('button');
    el.type = 'button';
    el.className = cls;
    el.textContent = label;
    el.addEventListener('click', fn);
    head.appendChild(el);
  }
  // A stopped live bin can be resumed: a deliberate re-activation with fresh anchors.
  if (!b.active) btn('Activate', 'primary-btn', function () { binsActivateFlow(b); });
  else if (rot.retired) btn('Resume', 'primary-btn', function () { binsActivateFlow(b); });
  // Waking by hand: the bin's closed terminals start now and stay up until the next
  // handover — for checking logins mid-rest without touching the rotation.
  if (!b.active && !b.held && rot.waking !== b.id && asleepN) {
    btn('Wake', 'plain-btn', function () { bact(api().bins_wake(b.id)); });
  }
  btn('Add account…', 'plain-btn', function () { binsAssignFlow(b); });
  btn(b.posture === 'conservative' ? 'Mark normal' : 'Mark conservative', 'plain-btn', function () {
    bact(api().bins_posture(b.id, b.posture === 'conservative' ? 'normal' : 'conservative'));
  });
  btn('Rename', 'plain-btn', function () { binsRenameFlow(b); });
  btn('Delete', 'danger-btn', function () { binsDeleteFlow(b); });
  card.appendChild(head);

  var rows = document.createElement('div');
  rows.className = 'prop-chain';
  if (!b.members.length) {
    var none = document.createElement('div');
    none.className = 'muted small prop-stage';
    none.textContent = 'empty — add the accounts this bin trades as one unit';
    rows.appendChild(none);
  }
  b.members.forEach(function (m) {
    var row = document.createElement('div');
    row.className = 'prop-stage' + (b.active ? ' current' : '');
    var who = document.createElement('span');
    who.className = 'prop-stage-name';
    who.textContent = m.name;
    if (m.name !== m.key) who.dataset.tip = m.key;
    row.appendChild(who);
    var where = document.createElement('span');
    where.className = 'muted small';
    where.textContent = m.dormant
      ? 'asleep — terminal closed'
      : (m.connected ? 'on ' + m.connected : 'not connected');
    row.appendChild(where);
    var book = document.createElement('span');
    book.className = 'muted small mono';
    if (m.dormant) {
      // Dormant implies seen flat; the equity is the last connection's reading.
      book.textContent = 'flat'
        + (m.lastEquity === null || m.lastEquity === undefined
          ? ''
          : ' · ~' + money(m.lastEquity) + ' (' + agoWord(m.lastSeen) + ')');
    } else {
      book.textContent = (m.open === null || m.open === undefined ? '? open' : m.open + ' open')
        + (m.equity === null || m.equity === undefined ? '' : ' · ' + money(m.equity));
    }
    row.appendChild(book);
    if (m.idleTier) {
      row.appendChild(pill(
        (m.idleFill === false ? 'NO FILL ' : 'IDLE ') + m.idleDays + 'D', m.idleTier));
    } else if (m.idleDays !== null && m.idleDays !== undefined) {
      var ago = document.createElement('span');
      ago.className = 'muted small';
      ago.textContent = m.idleFill === false
        ? (m.idleDays === 0 ? 'no fill yet' : 'no fill yet · ' + m.idleDays + 'd')
        : (m.idleDays === 0 ? 'traded today' : 'last fill ' + m.idleDays + 'd ago');
      row.appendChild(ago);
    }
    var gap = document.createElement('span');
    gap.className = 'toolbar-space';
    row.appendChild(gap);
    var out = document.createElement('button');
    out.type = 'button';
    out.className = 'linklike muted';
    out.textContent = 'Unbin';
    out.addEventListener('click', function () {
      bact(api().bins_assign(m.key, null));
    });
    row.appendChild(out);
    rows.appendChild(row);
  });
  card.appendChild(rows);
  return card;
}

function agoWord(ts) {
  var s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 90) return 'just now';
  if (s < 5400) return Math.round(s / 60) + ' min ago';
  if (s < 129600) return Math.round(s / 3600) + ' h ago';
  return Math.round(s / 86400) + ' d ago';
}

function renderBinsJoins(live) {
  // Flagged accounts the binner has placed: each lands in its bin at its next flat
  // moment, once the short veto window passes. Dismiss is the veto — it unticks the
  // account's "joins the rotation" flag, so nothing re-proposes until it is ticked
  // again on the account's own page.
  var box = $('bins-joins');
  var joins = live.joins || [];
  if (!joins.length) {
    box.hidden = true;
    box.textContent = '';
    return;
  }
  box.hidden = false;
  box.textContent = '';
  var head = document.createElement('div');
  head.className = 'prop-head';
  var name = document.createElement('span');
  name.className = 'prop-name';
  name.textContent = 'Joining';
  head.appendChild(name);
  var sub = document.createElement('span');
  sub.className = 'muted small';
  sub.textContent = joins.length + ' flagged account' + (joins.length === 1 ? '' : 's')
    + ' — each lands at its own flat moment; Dismiss unticks its flag';
  head.appendChild(sub);
  box.appendChild(head);
  var rows = document.createElement('div');
  rows.className = 'prop-chain';
  joins.forEach(function (j) {
    var row = document.createElement('div');
    row.className = 'prop-stage';
    var tag = document.createElement('span');
    tag.className = 'prop-stage-tag ' + (j.bin ? 'green' : 'yellow');
    tag.textContent = j.bin ? '→ join' : '… waiting';
    row.appendChild(tag);
    var who = document.createElement('span');
    who.className = 'prop-stage-name';
    who.textContent = j.name;
    if (j.name !== j.key) who.dataset.tip = j.key;
    row.appendChild(who);
    var said = document.createElement('span');
    said.className = 'muted small';
    said.textContent = j.bin
      ? '→ ' + j.bin + ' at its next flat moment'
      : (j.note || 'no feasible bin yet');
    row.appendChild(said);
    var space = document.createElement('span');
    space.className = 'toolbar-space';
    row.appendChild(space);
    var dismiss = document.createElement('button');
    dismiss.type = 'button';
    dismiss.className = 'plain-btn';
    dismiss.textContent = 'Dismiss';
    dismiss.addEventListener('click', function () {
      bact(api().bins_dismiss_join(j.key));
    });
    row.appendChild(dismiss);
    rows.appendChild(row);
  });
  box.appendChild(rows);
}

function renderBinsProposal(live) {
  var box = $('bins-proposal');
  var p = live.proposal;
  if (!p || (!p.moves.length && !p.notes.length)) {
    box.hidden = true;
    box.textContent = '';
    return;
  }
  box.hidden = false;
  box.textContent = '';
  var head = document.createElement('div');
  head.className = 'prop-head';
  var name = document.createElement('span');
  name.className = 'prop-name';
  name.textContent = 'Proposal';
  head.appendChild(name);
  var sub = document.createElement('span');
  sub.className = 'muted small';
  var bits = [p.moves.length + ' move' + (p.moves.length === 1 ? '' : 's')];
  if (p.computedAt) bits.push(agoWord(p.computedAt));
  if (p.touchesLive) bits.push('touches the live bin — applies at a flat moment');
  sub.textContent = bits.join(' · ');
  head.appendChild(sub);
  var space = document.createElement('span');
  space.className = 'toolbar-space';
  head.appendChild(space);
  if (p.moves.length) {
    var apply = document.createElement('button');
    apply.type = 'button';
    apply.className = 'primary-btn';
    apply.textContent = 'Apply moves';
    apply.addEventListener('click', function () {
      confirmModal(
        'Apply the proposal?',
        p.moves.length + ' account move(s) between bins.'
        + (p.touchesLive
          ? ' It touches the live bin, so it only lands while that bin’s book is flat'
            + ' — the engine checks and says so otherwise.'
          : ' No move touches the live bin, so nothing changes what trades right now.')
        + ' A move the fleet has outrun is skipped and said.',
        'Apply it', false,
        function () { bact(api().bins_apply()); }
      );
    });
    head.appendChild(apply);
  }
  var dismiss = document.createElement('button');
  dismiss.type = 'button';
  dismiss.className = 'plain-btn';
  dismiss.textContent = 'Dismiss';
  dismiss.addEventListener('click', function () { bact(api().bins_dismiss()); });
  head.appendChild(dismiss);
  box.appendChild(head);
  var rows = document.createElement('div');
  rows.className = 'prop-chain';
  p.moves.forEach(function (m) {
    var row = document.createElement('div');
    row.className = 'prop-stage';
    var tag = document.createElement('span');
    tag.className = 'prop-stage-tag yellow';
    tag.textContent = '⇄ move';
    row.appendChild(tag);
    var who = document.createElement('span');
    who.className = 'prop-stage-name';
    who.textContent = m.name;
    if (m.name !== m.key) who.dataset.tip = m.key;
    row.appendChild(who);
    var said = document.createElement('span');
    said.className = 'muted small';
    said.textContent = m.from + ' → ' + m.to + (m.why ? ' — ' + m.why : '');
    row.appendChild(said);
    rows.appendChild(row);
  });
  p.notes.forEach(function (n) {
    var row = document.createElement('div');
    row.className = 'prop-stage';
    var tag = document.createElement('span');
    tag.className = 'prop-stage-tag muted';
    tag.textContent = 'note';
    row.appendChild(tag);
    var said = document.createElement('span');
    said.className = 'muted small';
    said.textContent = n;
    row.appendChild(said);
    rows.appendChild(row);
  });
  box.appendChild(rows);
}

function binsNameModal(title, start, go, fn) {
  var body = document.createElement('div');
  var note = document.createElement('p');
  note.className = 'muted';
  note.textContent = 'Name the bin the way you say it — the cohort, not the week. '
    + 'Up to 32 characters, and no two alike.';
  body.appendChild(note);
  var field = document.createElement('div');
  field.className = 'field';
  var label = document.createElement('label');
  label.className = 'flabel';
  label.setAttribute('for', 'bn-name');
  label.textContent = 'Name';
  var input = document.createElement('input');
  input.id = 'bn-name';
  input.autocomplete = 'off';
  input.maxLength = 32;
  input.value = start || '';
  field.appendChild(label);
  field.appendChild(input);
  body.appendChild(field);
  showModal({
    title: title,
    body: body,
    confirm: go,
    onConfirm: function () { fn(input.value); }
  });
  input.focus();
  input.select();
}

function binsNewFlow() {
  binsNameModal('New bin', '', 'Create it', function (name) {
    bact(api().bins_create(name));
  });
}

function binsRenameFlow(b) {
  binsNameModal('Rename ' + b.name, b.name, 'Save the name', function (name) {
    bact(api().bins_rename(b.id, name));
  });
}

function binsDeleteFlow(b) {
  confirmModal(
    'Delete ' + b.name + '?',
    'Its accounts become unbinned and trade by their own settings again. '
    + 'Nothing is closed or logged out.',
    'Delete it', true,
    function () { bact(api().bins_delete(b.id)); }
  );
}

function binsAssignFlow(b) {
  // Clicks mark any number of accounts, the one button adds them all; the search box
  // narrows without dropping marks made before the search.
  var live = BN.live;
  if (!live) return;
  if (!live.binnable.length) {
    toast('No account to add: every slave account the copier knows is already binned.', 'bad');
    return;
  }
  var picked = {};
  var body = document.createElement('div');
  var input = document.createElement('input');
  input.className = 'pick-search';
  input.placeholder = 'search name, account id, server…';
  input.autocomplete = 'off';
  input.spellcheck = false;
  body.appendChild(input);
  var list = document.createElement('div');
  list.className = 'pick-list';
  body.appendChild(list);
  var ok = $('modal-confirm');
  function say() {
    var n = Object.keys(picked).length;
    ok.disabled = !n;
    ok.textContent = n > 1 ? 'Add ' + n + ' accounts' : 'Add the account';
  }
  function build() {
    list.textContent = '';
    var terms = input.value.toLowerCase().split(/\s+/).filter(function (t) { return t; });
    live.binnable.forEach(function (a) {
      var hay = (a.name + ' ' + a.key).toLowerCase();
      if (!terms.every(function (t) { return hay.indexOf(t) >= 0; })) return;
      var row = document.createElement('button');
      row.type = 'button';
      row.className = 'pick-item' + (picked[a.key] ? ' picked' : '');
      row.appendChild(cardLine('pick-label', a.name));
      if (a.name !== a.key) row.appendChild(cardLine('pick-sub muted', a.key));
      row.addEventListener('click', function () {
        if (picked[a.key]) delete picked[a.key]; else picked[a.key] = true;
        row.className = 'pick-item' + (picked[a.key] ? ' picked' : '');
        say();
      });
      list.appendChild(row);
    });
    if (!list.childNodes.length) {
      list.appendChild(cardLine('muted gp-none', 'nothing matches that search'));
    }
  }
  build();
  input.addEventListener('input', build);
  input.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') {
      var first = list.querySelector('.pick-item');
      if (first) first.click();
    }
  });
  showModal({
    title: 'Add which accounts to ' + b.name + '?',
    body: body,
    confirm: 'Add the account',
    onConfirm: function () { bact(api().bins_assign_many(Object.keys(picked), b.id)); }
  });
  say();
  input.focus();
}

function binsSetupFlow() {
  // Bins from nothing: pick who joins the rotation, the binner lays them out (K from
  // the count, a conservative bin for phase-2/funded, same-firm accounts apart,
  // values balanced). Marks default to everyone — unticking is the opt-out — and
  // nothing trades until a bin is activated.
  var live = BN.live;
  if (!live) return;
  if (!live.binnable.length) {
    toast('No account to bin: connect or log the slave accounts in first.', 'bad');
    return;
  }
  var picked = {};
  // Accounts flagged "joins the rotation" on their own page are the pre-pick; with no
  // flags set anywhere, everyone starts ticked and unticking stays the opt-out.
  var flagged = live.binnable.some(function (a) { return a.pool; });
  live.binnable.forEach(function (a) { if (!flagged || a.pool) picked[a.key] = true; });
  var body = document.createElement('div');
  var note = document.createElement('p');
  note.className = 'muted';
  note.textContent = 'These accounts join the rotation; untick any that should keep '
    + 'trading on every signal. Phase and challenge cost come from the account’s prop '
    + 'designation — asked when linking, editable under Details… — and phase 2 and up '
    + 'get the conservative bin. Fill those in first for accurate grouping. Nothing '
    + 'trades until you activate a bin.'
    + (flagged ? ' Accounts flagged “joins the rotation” on their page are pre-picked.' : '');
  body.appendChild(note);
  var list = document.createElement('div');
  list.className = 'pick-list';
  body.appendChild(list);
  var ok = $('modal-confirm');
  function say() {
    var n = Object.keys(picked).length;
    ok.disabled = !n;
    ok.textContent = 'Create bins for ' + n + ' account' + (n === 1 ? '' : 's');
  }
  live.binnable.forEach(function (a) {
    var row = document.createElement('button');
    row.type = 'button';
    row.className = 'pick-item' + (picked[a.key] ? ' picked' : '');
    row.appendChild(cardLine('pick-label', a.name));
    var bits = [];
    if (a.name !== a.key) bits.push(a.key);
    if (a.stage) bits.push(phaseWord(a.stage));
    else bits.push('not marked a prop');
    bits.push(a.fee ? '$' + a.fee + ' fee' : 'no fee entered');
    if (a.pool) bits.push('joins the rotation');
    row.appendChild(cardLine('pick-sub muted', bits.join(' · ')));
    row.addEventListener('click', function () {
      if (picked[a.key]) delete picked[a.key]; else picked[a.key] = true;
      row.className = 'pick-item' + (picked[a.key] ? ' picked' : '');
      say();
    });
    list.appendChild(row);
  });
  showModal({
    title: 'Set up the rotation’s bins?',
    body: body,
    confirm: 'Create the bins',
    onConfirm: function () { bact(api().bins_setup(Object.keys(picked))); }
  });
  say();
}

function binsActivateFlow(b) {
  var rot = BN.live ? BN.live.rotation : null;
  var said;
  if (rot && rot.active === b.id && rot.retired) {
    said = b.name + ' stopped this period; resuming it takes fresh equity anchors and '
      + 'its accounts trade again. Its book must be flat first.';
  } else if (rot && rot.active) {
    said = b.name + ' takes over from ' + rot.activeName + '. The handover needs '
      + rot.activeName + '’s book flat — open copies and resting orders block it — '
      + 'and from then on only ' + b.name + '’s accounts take new trades.';
  } else {
    said = 'This starts the rotation: ' + b.name + '’s accounts trade, and every other '
      + 'binned account rests (no new trades; open copies stay managed). Accounts in '
      + 'no bin are untouched.';
  }
  var asleepN = b.members.filter(function (m) { return m.dormant; }).length;
  if (asleepN) {
    said += ' ' + asleepN + ' of its terminal' + (asleepN === 1 ? ' is' : 's are')
      + ' asleep: they start first, and the bin goes live when they connect (up to ~2 min), '
      + 'the wheel resting meanwhile.';
  }
  confirmModal('Activate ' + b.name + '?', said, 'Activate it', false,
    function () { binsActivateGo(b, false); });
}

function binsActivateGo(b, anyway) {
  // The cooldown gate's handshake: after a stop, activating early comes back as a
  // `confirm` question instead of a result, and only a second, eyes-open click passes.
  api().bins_activate(b.id, !!anyway).then(function (r) {
    if (r && r.confirm) {
      confirmModal('Activate ' + b.name + ' early?', r.confirm, 'Activate anyway', true,
        function () { binsActivateGo(b, true); });
      return;
    }
    toast(r.message, r.ok ? 'ok' : 'bad');
    BN.drawn = '';
    pollBins();
  }, function () { toast('the engine did not answer; try again', 'bad'); });
}

function binsBreakersFlow() {
  var rot = BN.live ? BN.live.rotation : null;
  var body = document.createElement('div');
  var note = document.createElement('p');
  note.className = 'muted';
  note.textContent = 'The circuit breaker: when the live bin’s combined equity falls this far '
    + 'below where it started the period, the bin stops — its copies are closed, the whole '
    + 'wheel rests — and the next activation waits out the cooldown (going early asks an '
    + 'explicit are-you-sure). 0 switches the stop off.';
  body.appendChild(note);
  function field(id, label, value) {
    var wrap = document.createElement('div');
    wrap.className = 'field';
    var lab = document.createElement('label');
    lab.className = 'flabel';
    lab.setAttribute('for', id);
    lab.textContent = label;
    var input = document.createElement('input');
    input.id = id;
    input.autocomplete = 'off';
    input.value = value;
    wrap.appendChild(lab);
    wrap.appendChild(input);
    body.appendChild(wrap);
    return input;
  }
  var stop = field('bn-stop', 'Period stop, % down (0 = off)',
    rot ? String(rot.stopPct) : '3');
  var rest = field('bn-cool', 'Cooldown, days', rot ? String(rot.cooldownDays) : '1');
  var tickWrap = document.createElement('div');
  tickWrap.className = 'tick-wrap';
  var dorm = document.createElement('input');
  dorm.type = 'checkbox';
  dorm.id = 'bn-dorm';
  dorm.checked = rot ? !!rot.dormancy : true;
  var dormLabel = document.createElement('label');
  dormLabel.className = 'flabel';
  dormLabel.setAttribute('for', 'bn-dorm');
  dormLabel.textContent = 'a resting bin’s terminals are closed (they start again at wake or activation)';
  tickWrap.appendChild(dorm);
  tickWrap.appendChild(dormLabel);
  body.appendChild(tickWrap);
  showModal({
    title: 'Circuit breaker',
    body: body,
    confirm: 'Save the breaker',
    onConfirm: function () {
      bact(api().bins_set_breakers(stop.value, rest.value, dorm.checked));
    }
  });
  stop.focus();
  stop.select();
}

function binsPeriodFlow() {
  var rot = BN.live ? BN.live.rotation : null;
  var body = document.createElement('div');
  body.className = 'period-form';

  // The length, as the sentence it is: "one bin stays live for [7] days".
  var row = document.createElement('div');
  row.className = 'period-row';
  var lead = document.createElement('label');
  lead.className = 'period-say';
  lead.setAttribute('for', 'bn-period');
  lead.textContent = 'One bin stays live for';
  var input = document.createElement('input');
  input.id = 'bn-period';
  input.className = 'mono';
  input.inputMode = 'numeric';
  input.autocomplete = 'off';
  input.value = rot ? String(rot.periodDays) : '7';
  var tail = document.createElement('span');
  tail.className = 'period-say';
  tail.textContent = 'days';
  row.appendChild(lead);
  row.appendChild(input);
  row.appendChild(tail);
  body.appendChild(row);
  var note = document.createElement('span');
  note.className = 'field-note muted';
  note.textContent = '3 to 30 · counted in local days — a 7-day period begun on a Tuesday '
    + 'is up the next Tuesday from midnight, whatever the hour of the click · with weekly '
    + 'bins, up to 4 bins keep every account inside a ~21-day idle gap';
  body.appendChild(note);

  var hr = document.createElement('div');
  hr.className = 'hairline';
  body.appendChild(hr);

  // The handover itself: a real two-way choice, not a tick hiding in the corner.
  var segLabel = document.createElement('span');
  segLabel.className = 'flabel';
  segLabel.textContent = 'When the period is up';
  body.appendChild(segLabel);
  var seg = document.createElement('div');
  seg.className = 'seg-row seg-stack period-seg';
  seg.setAttribute('role', 'group');
  seg.setAttribute('aria-label', 'When the period is up');
  function opt(title, sub) {
    var b = document.createElement('button');
    b.type = 'button';
    var t = document.createElement('span');
    t.className = 'period-opt-title';
    t.textContent = title;
    var s = document.createElement('span');
    s.className = 'period-opt-sub';
    s.textContent = sub;
    b.appendChild(t);
    b.appendChild(s);
    b.addEventListener('click', function () {
      seg.querySelectorAll('button').forEach(function (x) {
        x.setAttribute('aria-pressed', String(x === b));
      });
    });
    seg.appendChild(b);
    return b;
  }
  var manual = opt('The page advises — the handover is your click',
    'the banner names the most idle bin and waits for your hand');
  var autoB = opt('Hands over by itself',
    'to the most idle bin, at the outgoing bin’s next flat moment');
  manual.setAttribute('aria-pressed', String(!(rot && rot.auto)));
  autoB.setAttribute('aria-pressed', String(!!(rot && rot.auto)));
  body.appendChild(seg);
  var note2 = document.createElement('span');
  note2.className = 'field-note muted';
  note2.textContent = 'a stopped wheel is never resumed by itself — after the circuit '
    + 'breaker, the restart stays your deliberate click';
  body.appendChild(note2);

  showModal({
    title: 'Rotation period',
    body: body,
    confirm: 'Save the period',
    onConfirm: function () {
      bact(api().bins_period(input.value, autoB.getAttribute('aria-pressed') === 'true'));
    }
  });
  input.focus();
  input.select();
}

function binsStopFlow() {
  confirmModal(
    'Stop the rotation?',
    'No bin is live afterwards: nothing rests, every slave trades by its own settings, '
    + 'and the inactivity clocks are on their own — watch the idle badges.',
    'Stop it', true,
    function () { bact(api().bins_stop()); }
  );
}

// --- the news page -------------------------------------------------------------------------
// The week's calendar, and against each release what the news rules will do. The engine
// words the GUARD column from the rules' own parameters; this page only filters and draws.
var N = {
  live: null,
  drawn: '',
  ccy: 'all',       // 'all' or a currency code
  impact: 'all',    // 'all' | 'high' | 'highmed'
  mine: false,      // only currencies the open book touches
  ccyDd: null,      // the currency dropdown, rebuilt only when the week's currencies change
  ccyKey: '',
  impactDd: null,
  scanning: false
};
try {
  N.ccy = localStorage.getItem('dt-news-ccy') || 'all';
  N.impact = localStorage.getItem('dt-news-impact') || 'all';
  N.mine = localStorage.getItem('dt-news-mine') === '1';
} catch (e) { /* defaults are fine */ }

var pollNews = statePoll('news', 1000, function () {
  return api().news_state();
}, N, function () { renderNews(); });

function newsFilterPass(e, mineList) {
  // An 'ALL' release (an OPEC meeting) belongs to no one currency and moves everything,
  // so no currency narrowing ever hides it.
  if (N.ccy !== 'all' && e.ccy !== N.ccy && e.ccy !== 'ALL') return false;
  if (N.impact === 'high' && e.impact !== 'High') return false;
  if (N.impact === 'highmed' && e.impact !== 'High' && e.impact !== 'Medium') return false;
  if (N.mine && mineList && mineList.length && e.ccy !== 'ALL'
    && mineList.indexOf(e.ccy) < 0) return false;
  return true;
}

function impactPill(impact) {
  var map = { High: ['HIGH', 'red'], Medium: ['MED', 'yellow'], Low: ['LOW', 'muted'], Holiday: ['HOL', 'muted'] };
  var hit = map[impact] || [String(impact).toUpperCase(), 'muted'];
  var s = document.createElement('span');
  s.className = 'pill ' + hit[1];
  s.textContent = hit[0];
  return s;
}

function renderNews() {
  var live = N.live;
  if (!live) return;
  var key = JSON.stringify(live) + '|' + N.ccy + '|' + N.impact + '|' + N.mine;
  if (key === N.drawn) return;
  N.drawn = key;

  $('news-scanned').textContent = 'Forex Factory weekly feed · '
    + (live.scanned ? 'scanned ' + live.scanned : 'not scanned yet') + ' · times are local';
  $('news-problem').hidden = live.known;
  if (!live.known) $('news-problem').textContent = live.said;
  $('news-norule').hidden = live.ruled;
  $('news-filters').hidden = !live.known;
  $('news-how').hidden = !live.ruled;

  var nx = live.next;
  $('news-next').hidden = !nx;
  if (nx) {
    var pill = $('news-next-impact');
    pill.textContent = nx.impact === 'High' ? 'HIGH' : nx.impact === 'Medium' ? 'MED' : nx.impact.toUpperCase();
    pill.className = 'pill ' + (nx.impact === 'High' ? 'red' : 'yellow');
    $('news-next-title').textContent = nx.ccy + ' · ' + nx.title;
    $('news-next-when').textContent = nx.clock + ' · ' + nx.inWords;
    $('news-next-guard').textContent = nx.guard;
  }

  // The dropdowns: impact once, currency again whenever the week's list changes.
  if (!N.impactDd) {
    var idd = makeChoiceDropdown({
      value: N.impact,
      choices: [['all', 'Everything'], ['high', 'High only'], ['highmed', 'High + medium']]
    }, function () {
      N.impact = idd.value();
      try { localStorage.setItem('dt-news-impact', N.impact); } catch (e) { /* fine */ }
      renderNews();
    });
    N.impactDd = idd;
    $('news-impact').appendChild(idd.el);
  }
  var ccyKey = live.currencies.join(',');
  if (!N.ccyDd || N.ccyKey !== ccyKey) {
    N.ccyKey = ccyKey;
    var choices = [['all', 'All currencies']];
    live.currencies.forEach(function (c) { choices.push([c, c]); });
    if (!choices.some(function (c) { return c[0] === N.ccy; })) N.ccy = 'all';
    var dd = makeChoiceDropdown({ value: N.ccy, choices: choices }, function () {
      N.ccy = dd.value();
      try { localStorage.setItem('dt-news-ccy', N.ccy); } catch (e) { /* fine */ }
      renderNews();
    });
    N.ccyDd = dd;
    var ccyRoot = $('news-ccy');
    ccyRoot.textContent = '';
    ccyRoot.appendChild(dd.el);
  }

  // The narrowing tick is honest about when it cannot narrow.
  var mc = live.myCurrencies;
  var mine = $('news-mine');
  mine.checked = N.mine;
  mine.disabled = !mc || !mc.length;
  var mineLabel = document.querySelector('label[for="news-mine"]');
  if (mc === null) {
    mineLabel.dataset.tip = 'a symbol in the book cannot be read, so any news moves it';
  } else if (!mc.length) {
    mineLabel.dataset.tip = 'nothing is open to narrow by';
  } else {
    mineLabel.dataset.tip = 'shows ' + mc.join(', ');
  }

  var days = $('news-days');
  days.textContent = '';
  var sections = [];
  var shown = 0;
  live.events.forEach(function (e) {
    if (!newsFilterPass(e, mc)) return;
    shown++;
    var last = sections[sections.length - 1];
    if (!last || last.day !== e.day) {
      last = { day: e.day, rows: [] };
      sections.push(last);
    }
    last.rows.push(e);
  });
  sections.forEach(function (sec) { days.appendChild(newsDaySection(sec)); });
  if (live.known && !live.events.length) {
    $('news-empty').textContent = 'No more releases this week.';
    $('news-empty').hidden = false;
  } else {
    $('news-empty').textContent = 'Nothing matches the filter.';
    $('news-empty').hidden = !live.known || shown > 0;
  }
}

function newsDaySection(sec) {
  var panel = document.createElement('section');
  panel.className = 'panel news-day';
  panel.setAttribute('aria-label', sec.day);
  var h = document.createElement('h2');
  h.className = 'news-day-head';
  h.textContent = sec.day;
  panel.appendChild(h);
  var scroll = document.createElement('div');
  scroll.className = 'table-scroll';
  var table = document.createElement('div');
  table.setAttribute('role', 'table');
  table.setAttribute('aria-label', sec.day + ' releases');
  table.className = 'news-table';
  var head = document.createElement('div');
  head.setAttribute('role', 'row');
  head.className = 'nrow nrow-head';
  ['TIME', 'CCY', 'IMPACT', 'EVENT', 'FORECAST', 'PREVIOUS', 'GUARD'].forEach(function (t) {
    var c = document.createElement('span');
    c.setAttribute('role', 'columnheader');
    c.textContent = t;
    head.appendChild(c);
  });
  table.appendChild(head);
  sec.rows.forEach(function (e) { table.appendChild(newsRow(e)); });
  scroll.appendChild(table);
  panel.appendChild(scroll);
  return panel;
}

function newsRow(e) {
  var row = document.createElement('div');
  row.setAttribute('role', 'row');
  row.className = 'nrow' + (e.guarded ? ' guarded' : '') + (e.past ? ' past' : '');
  function cell(cls, text) {
    var c = document.createElement('span');
    c.setAttribute('role', 'cell');
    c.className = cls;
    c.textContent = text;
    return c;
  }
  row.appendChild(cell('mono nc-time', e.time));
  row.appendChild(cell('mono nc-ccy', e.ccy));
  var ic = document.createElement('span');
  ic.setAttribute('role', 'cell');
  ic.appendChild(impactPill(e.impact));
  row.appendChild(ic);
  row.appendChild(cell('nc-event', e.title));
  row.appendChild(cell('mono nc-num', e.forecast || '—'));
  row.appendChild(cell('mono nc-num muted', e.previous || '—'));
  row.appendChild(cell(e.guarded ? 'nc-guard' : 'nc-guard muted', e.guard || '—'));
  return row;
}

// --- the history page ----------------------------------------------------------------------
// What became of each copied trade on each slave, read back from the on-disk history: a card
// per copied trade, every step taken with it under it. The bridge narrows to the filter and
// words every row; this page only asks and draws.
var H = {
  live: null,
  drawn: '',
  tid: 'all',       // 'all' or one slave's terminal id
  symbol: 'all',    // 'all' or one symbol
  failed: false,    // only trades with a failed step
  find: '',         // substring of ticket / symbol / label / slave name
  slaveDd: null, slaveKey: '',
  symbolDd: null, symbolKey: ''
};

var histAsked = 0;   // stamps each ask, so a slow answer can never cover a newer one
var histAnswered = 0;
// The history is an after-the-fact read of everything kept; two seconds is the TUI's
// own pace for it, and the answer is the heaviest poll the bridge serves.
var pollHistory = registerPoll('history', 2000, function (fresh) {
  if (!fresh && histAnswered < histAsked) return; // one in flight is enough for a poll
  var stamp = ++histAsked;
  api().history_state(H.tid, H.symbol, H.failed, H.find).then(function (live) {
    if (stamp <= histAnswered) return;
    histAnswered = stamp;
    H.live = live;
    renderHistory();
  }, function () { if (stamp > histAnswered) histAnswered = stamp; });
});

function histFilterChanged() {
  // The narrowing happens in the bridge, so a changed filter asks afresh at once.
  H.drawn = '';
  pollHistory(true);
}

var HIST_STATUS_TONE = {
  open: 'blue', resting: 'blue', closed: 'green',
  cancelled: 'muted', orphaned: 'yellow', 'not copied': 'red', seen: 'muted'
};

function renderHistory() {
  var live = H.live;
  if (!live) return;
  var key = JSON.stringify(live);
  if (key === H.drawn) return;
  H.drawn = key;

  $('hist-sub').textContent =
    'One card per copied trade, its steps under it · kept ' + live.days + ' days';
  $('hist-filters').hidden = !live.total && !live.slaves.length;

  // The dropdowns, rebuilt only when their choices change under them.
  var slaveKey = live.slaves.map(function (s) { return s.tid + '|' + s.name; }).join(',');
  if (!H.slaveDd || H.slaveKey !== slaveKey) {
    H.slaveKey = slaveKey;
    var sChoices = [['all', 'All slaves']];
    live.slaves.forEach(function (s) { sChoices.push([s.tid, s.name]); });
    if (!sChoices.some(function (c) { return c[0] === H.tid; })) H.tid = 'all';
    var sdd = makeChoiceDropdown({ value: H.tid, choices: sChoices }, function () {
      H.tid = sdd.value();
      histFilterChanged();
    });
    H.slaveDd = sdd;
    var sRoot = $('hist-slave');
    sRoot.textContent = '';
    sRoot.appendChild(sdd.el);
  }
  var symbolKey = live.symbols.join(',');
  if (!H.symbolDd || H.symbolKey !== symbolKey) {
    H.symbolKey = symbolKey;
    var yChoices = [['all', 'All symbols']];
    live.symbols.forEach(function (s) { yChoices.push([s, s]); });
    if (!yChoices.some(function (c) { return c[0] === H.symbol; })) H.symbol = 'all';
    var ydd = makeChoiceDropdown({ value: H.symbol, choices: yChoices }, function () {
      H.symbol = ydd.value();
      histFilterChanged();
    });
    H.symbolDd = ydd;
    var yRoot = $('hist-symbol');
    yRoot.textContent = '';
    yRoot.appendChild(ydd.el);
  }

  $('hist-count').textContent = live.matched === live.total
    ? live.total + (live.total === 1 ? ' trade' : ' trades')
    : live.matched + ' of ' + live.total;

  var cards = $('hist-cards');
  cards.textContent = '';
  live.trades.forEach(function (t) { cards.appendChild(histCard(t)); });

  var empty = $('hist-empty');
  if (!live.total) {
    empty.textContent = live.slaves.length
      ? 'No trade copied yet: each one appears here when it is copied, with every step '
        + 'taken with it after.'
      : 'No slave yet — trades appear here as they are copied.';
    empty.hidden = false;
  } else if (!live.matched) {
    empty.textContent = 'Nothing matches the filter.';
    empty.hidden = false;
  } else {
    empty.hidden = true;
  }

  var more = $('hist-more');
  more.hidden = live.matched <= live.trades.length;
  if (!more.hidden) {
    more.textContent = 'Showing the ' + live.trades.length
      + ' most recently copied — narrow the filter to reach the older ones.';
  }
}

function histCard(t) {
  var card = document.createElement('article');
  card.className = 'hcard' + (t.problems ? ' failed' : '');
  card.setAttribute('aria-label', t.symbol + ' ' + t.label + ' on ' + t.slave);

  var head = document.createElement('div');
  head.className = 'hcard-head';
  var title = document.createElement('span');
  title.className = 'hcard-title';
  title.appendChild(document.createTextNode(t.symbol + ' '));
  var side = document.createElement('span');
  side.className = t.label.indexOf('sell') === 0 ? 'red' : 'blue';
  side.textContent = t.label + (t.lots === null || t.lots === undefined ? '' : ' ' + t.lots);
  title.appendChild(side);
  head.appendChild(title);
  var route = document.createElement('span');
  route.className = 'mono hcard-route';
  route.textContent = 'master #' + t.ticket + ' → ' + t.slave;
  head.appendChild(route);
  head.appendChild(pill(t.status.toUpperCase(), HIST_STATUS_TONE[t.status] || 'muted'));
  if (t.problems) head.appendChild(pill(t.problems + ' FAILED', 'red'));
  card.appendChild(head);

  var steps = document.createElement('div');
  steps.className = 'hsteps';
  t.steps.forEach(function (s) { steps.appendChild(histStep(s)); });
  card.appendChild(steps);
  return card;
}

function histStep(s) {
  var row = document.createElement('div');
  row.className = 'hstep' + (s.tone ? ' tone-' + s.tone : '');
  var line = document.createElement('div');
  line.className = 'hstep-line mono';
  var when = document.createElement('span');
  when.className = 'hstep-when';
  when.textContent = s.when;
  line.appendChild(when);
  var body = document.createElement('span');
  body.className = 'hstep-body';
  if (s.action) {
    var act = document.createElement('span');
    act.className = 'hstep-act';
    act.textContent = s.action.toUpperCase();
    body.appendChild(act);
    body.appendChild(document.createTextNode('  '));
  }
  var detail = document.createElement('span');
  detail.className = 'hstep-text';
  detail.textContent = s.detail;
  body.appendChild(detail);
  if (s.master) {
    var m = document.createElement('span');
    m.className = 'muted';
    m.textContent = ' · ' + s.master;
    body.appendChild(m);
  }
  line.appendChild(body);
  row.appendChild(line);
  if (s.guard) {
    // Under its step, so a trade a guard resized never reads as sized that way.
    var g = document.createElement('div');
    g.className = 'hstep-guard mono';
    var gw = document.createElement('span');
    gw.className = 'hstep-act';
    gw.textContent = 'GUARD';
    g.appendChild(gw);
    g.appendChild(document.createTextNode('  ' + s.guard));
    row.appendChild(g);
  }
  return row;
}

// --- the log dock --------------------------------------------------------------------------
// copier.log and the day book merged, docked under whatever page is up: the TUI log page's
// read and filters. The bridge narrows (terminal, problems only, word search) and the dock
// only draws, following the tail while the reader stays at the bottom.
var LG = {
  open: false,
  tid: '',          // '' = all terminals
  problems: false,
  find: '',
  h: 260,           // the dock's height; its top edge drags, and the choice is kept
  live: null,
  drawn: '',
  dd: null,
  ddKey: '',
  everDrawn: false  // first render pins the view to the newest line
};
try {
  LG.open = localStorage.getItem('dt-log-open') === '1';
  LG.problems = localStorage.getItem('dt-log-problems') === '1';
  var lgH = parseInt(localStorage.getItem('dt-log-h'), 10);
  if (isFinite(lgH)) LG.h = lgH;
} catch (e) { /* fine */ }

function logClampH(h) {
  // Never shorter than a few lines, never most of the window.
  return Math.max(120, Math.min(h, Math.round(window.innerHeight * 0.7)));
}

var logAsked = 0;
var logAnswered = 0;
function pollLog(fresh) {
  if (!window.pywebview || !LG.open) return;
  if (!fresh && logAnswered < logAsked) return; // one in flight is enough for a poll
  var stamp = ++logAsked;
  api().log_state(LG.tid, LG.problems, LG.find).then(function (live) {
    if (stamp <= logAnswered) return;
    logAnswered = stamp;
    LG.live = live;
    renderLog();
  }, function () { if (stamp > logAnswered) logAnswered = stamp; });
}

function logFilterChanged() {
  LG.drawn = '';
  pollLog(true);
}

function setLogOpen(open) {
  LG.open = open;
  $('logdock').hidden = !open;
  var btn = $('log-btn');
  btn.classList.toggle('active', open);
  btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  $('log-btn-chev').textContent = open ? '▾' : '▴';
  try { localStorage.setItem('dt-log-open', open ? '1' : ''); } catch (e) { /* fine */ }
  if (open) {
    $('logdock').style.height = logClampH(LG.h) + 'px';
    LG.drawn = '';
    LG.everDrawn = false;
    pollLog(true);
  }
}

function renderLog() {
  var live = LG.live;
  if (!live || !LG.open) return;
  var key = JSON.stringify(live) + '|' + LG.problems;
  if (key === LG.drawn) return;
  LG.drawn = key;

  // The terminal dropdown, rebuilt only when the choices change under it.
  var ddKey = live.terminals.map(function (t) { return t.tid + '|' + t.name; }).join(',');
  if (!LG.dd || LG.ddKey !== ddKey) {
    LG.ddKey = ddKey;
    var choices = [['', 'All terminals']];
    live.terminals.forEach(function (t) { choices.push([t.tid, t.name]); });
    if (!choices.some(function (c) { return c[0] === LG.tid; })) {
      // The picked terminal is gone: widen to everything and ask again at once, so the
      // rows never sit filtered by a terminal the dropdown no longer says.
      LG.tid = '';
      logFilterChanged();
    }
    var dd = makeChoiceDropdown({ value: LG.tid, choices: choices }, function () {
      LG.tid = dd.value();
      logFilterChanged();
    });
    LG.dd = dd;
    var root = $('log-from');
    root.textContent = '';
    root.appendChild(dd.el);
  }

  $('log-problems').checked = LG.problems;
  $('log-problems-label').textContent = 'problems only · ' + live.problems;
  $('log-count').textContent = live.matched > live.rows.length
    ? 'last ' + live.rows.length + ' of ' + live.matched
    : (live.matched ? live.matched + ' lines' : '');

  var rows = $('log-rows');
  var following = !LG.everDrawn
    || rows.scrollTop + rows.clientHeight >= rows.scrollHeight - 8;
  rows.textContent = '';
  live.rows.forEach(function (r) {
    var row = document.createElement('div');
    row.className = 'log-row lg-' + r.tone;
    row.appendChild(cardLine('lg-when', r.when));
    row.appendChild(cardLine('lg-who', r.who));
    row.appendChild(cardLine('lg-text', r.text));
    rows.appendChild(row);
  });
  $('log-empty').hidden = live.rows.length > 0;
  if (following) rows.scrollTop = rows.scrollHeight;
  LG.everDrawn = true;
}

// --- the typed-LIVE gate -----------------------------------------------------------------
function typedLiveModal(opts) {
  // The copier's own gate, the TUI GoLiveDialog: a dry run turns into live copying only
  // with LIVE typed -- the word unlocks the confirm button, so going live is never one
  // stray click, and the bridge checks the word again where the save takes it. The
  // caller brings only its own words: title, body paragraphs, confirm and field labels.
  var field = document.createElement('div');
  field.className = 'field';
  var label = document.createElement('label');
  label.className = 'flabel';
  label.setAttribute('for', 'st-live-word');
  label.textContent = opts.label;
  var input = document.createElement('input');
  input.id = 'st-live-word';
  input.autocomplete = 'off';
  input.spellcheck = false;
  field.appendChild(label);
  field.appendChild(input);
  opts.body.appendChild(field);
  showModal({
    title: opts.title,
    body: opts.body,
    confirm: opts.confirm,
    danger: true,
    onConfirm: function () { opts.onConfirm(input.value); }
  });
  var ok = $('modal-confirm');
  ok.disabled = true;
  input.addEventListener('input', function () {
    ok.disabled = input.value.trim() !== 'LIVE';
  });
  input.focus();
}

// --- the settings page -----------------------------------------------------------------
// The copier's own settings — the TUI g form as cards. What a value means, its bounds and
// the two gates on the mode (copying stopped, LIVE typed) are general_edit's on the bridge;
// this fills the fields, asks as they change, and never overwrites typing: the form refills
// from the engine only while it holds no edits.
// --- what every form card shares ----------------------------------------------------------
// Three cards edit saved state through the bridge -- the settings form, the symbol catalog,
// a terminal's own page -- and they hold the same contract: a refill never lands on typing,
// a save holds the button while the ask is out, field errors surface without losing what
// was typed, and success refills from what was saved. The contract lives here; each card
// brings its own fields, words and error surfaces.

function refillDue(store, dirty, serverKey) {
  // Only on the first show, after a save or revert (base cleared), or when the engine's
  // truth moved (another window, for instance) while the form holds no edits of its own.
  return store.base === null || (!dirty() && serverKey !== store.serverKey);
}

function saveForm(f) {
  // f: store, call(), render(), showErrors(errors), repoll() -- plus needLive(r) where a
  // save can ask for the typed word, saved() for a generation bump, and repollOnRefusal
  // where a refused save should still redraw from the engine's state (the catalog).
  var store = f.store;
  if (store.saving || !store.live) return;
  store.saving = true;
  f.render();
  f.call().then(function (r) {
    store.saving = false;
    if (r.needLive && f.needLive) { f.render(); f.needLive(r); return; }
    if (!r.ok) {
      f.render();
      f.showErrors(r.errors || {});
      if (r.message) toast(r.message, 'bad');
      if (f.repollOnRefusal) f.repoll();
      return;
    }
    if (r.messages) {
      r.messages.forEach(function (m) {
        toast(m.text, m.tone, m.tone === 'warn' || m.tone === 'bad' ? 9000 : 4500);
      });
    } else if (r.message) {
      toast(r.message, 'ok');
    }
    if (f.saved) f.saved();
    store.base = null; // the next answer refills the form from what was saved
    f.repoll();
  }, function () {
    store.saving = false;
    f.render();
    toast('The engine did not answer; try again.', 'bad');
    if (f.repollOnRefusal) f.repoll();
  });
}

var C = {
  live: null,      // last settings_state() answer
  base: null,      // what the fields were last filled from, as a key; null forces a refill
  serverKey: '',   // the engine's values at that fill, to notice an outside change
  saving: false
};

var CFG_INPUTS = ['cfg-poll', 'cfg-stale', 'cfg-retry', 'cfg-rescan', 'cfg-grace', 'cfg-hist'];
var CFG_NAMES = ['profile_mode', 'dry_run', 'poll_interval_ms', 'heartbeat_timeout_s',
  'reconnect_backoff_s', 'rescan_interval_s', 'join_grace_seconds', 'close_terminals',
  'history_days'];

function segValue(id) {
  var btn = document.querySelector('#' + id + ' button[aria-pressed="true"]');
  return btn ? btn.dataset.value : '';
}

function setSeg(id, value) {
  document.querySelectorAll('#' + id + ' button').forEach(function (b) {
    b.setAttribute('aria-pressed', String(b.dataset.value === value));
  });
}

function cfgCollect() {
  var raw = {
    dry_run: segValue('cfg-dry') === 'dry',
    close_terminals: segValue('cfg-closing')
  };
  CFG_INPUTS.forEach(function (id) { raw[$(id).dataset.name] = $(id).value; });
  return raw;
}

function cfgKeyNow() {
  return JSON.stringify([cfgCollect(), segValue('cfg-profile-mode')]);
}

function cfgDirty() {
  return C.base !== null && cfgKeyNow() !== C.base;
}

function cfgFill(live) {
  var v = live.values;
  CFG_INPUTS.forEach(function (id) { $(id).value = String(v[$(id).dataset.name]); });
  setSeg('cfg-dry', v.dry_run ? 'dry' : 'live');
  setSeg('cfg-closing', v.close_terminals);
  setSeg('cfg-profile-mode', live.profileMode);
  C.base = cfgKeyNow();
  C.serverKey = JSON.stringify([live.values, live.profileMode]);
  cfgShowErrors({});
  $('cfg-changes').textContent = '';
}

function cfgShowErrors(errors) {
  CFG_NAMES.forEach(function (name) {
    $('cfg-err-' + name).textContent = errors[name] || '';
  });
  $('cfg-err-general').textContent = errors[''] || '';
}

var settingsBusy = false;
var cfgGen = 0; // bumped when a save lands: an answer asked before it is stale and re-asked
var pollSettings = registerPoll('settings', 1000, function () {
  if (settingsBusy) return;
  settingsBusy = true;
  var gen = cfgGen;
  api().settings_state().then(function (live) {
    settingsBusy = false;
    // An edit landed while this answer was in flight: it is stale against the form, so
    // ask again rather than letting it overwrite what was just typed.
    if (gen !== cfgGen) { pollSettings(); return; }
    C.live = live;
    renderSettings();
  }, function () { settingsBusy = false; });
});

function renderSettings() {
  var live = C.live;
  if (!live) return;
  $('cfg-profile').textContent = 'profile ' + live.profile;

  // The line above the fields: what is true right now, in the TUI form's own words.
  var nowEl = $('cfg-mode-now');
  nowEl.textContent = '';
  var word = document.createElement('span');
  word.className = 'mode-word' + (live.dryRun ? '' : ' red');
  word.textContent = live.dryRun ? 'DRY RUN' : 'LIVE COPYING';
  nowEl.appendChild(word);
  var said = document.createElement('span');
  said.className = 'muted';
  said.textContent = live.dryRun
    ? ' · copies are only simulated now.'
    : ' · orders are being sent now.';
  nowEl.appendChild(said);
  var gate = document.createElement('span');
  gate.className = live.copying ? 'yellow' : 'muted';
  gate.textContent = live.copying
    ? ' Copying is running: halt it (the title bar) before changing the mode.'
    : ' Going live asks you to type LIVE.';
  nowEl.appendChild(gate);

  var serverKey = JSON.stringify([live.values, live.profileMode]);
  if (refillDue(C, cfgDirty, serverKey)) cfgFill(live);

  renderSaveButtons();
}

function renderSaveButtons() {
  // One Save for the page — the profile's settings and the shared catalog both land
  // from it — so it reads busy while either store is mid-save.
  var busy = C.saving || CAT.saving;
  $('cfg-save').textContent = busy ? 'Saving…' : 'Save';
  $('cfg-save').disabled = busy;
  $('cfg-revert').disabled = busy;
}

// --- the symbol catalog card ------------------------------------------------------------
// Its own save *call*, apart from the copier's whole-or-nothing form: the catalog is
// shared by every profile, so it lands whole on its own bridge call. The page's one Save
// button drives both stores — each save stands alone, and the changes line under the
// button says when the catalog rides along. The same refill rule as the form above:
// never onto typing.
var CAT = { live: null, base: null, serverKey: '', saving: false };
var CAT_CLASSES = ['indices', 'metals', 'energies', 'crypto', 'stocks'];

function catCollect() {
  var out = { currencies: $('cat-currencies').value, classes: {} };
  CAT_CLASSES.forEach(function (c) { out.classes[c] = $('cat-' + c).value; });
  return out;
}

function catDirty() {
  return CAT.base !== null && JSON.stringify(catCollect()) !== CAT.base;
}

function catGrow(el) {
  // The lists are long and scrolling two visible rows hides what is in a class, so the
  // field takes the height its content needs.
  el.style.height = 'auto';
  el.style.height = el.scrollHeight + 2 + 'px';
}

function catFill(live) {
  $('cat-currencies').value = live.currencies;
  CAT_CLASSES.forEach(function (c) { $('cat-' + c).value = (live.classes || {})[c] || ''; });
  ['currencies'].concat(CAT_CLASSES).forEach(function (c) { catGrow($('cat-' + c)); });
  CAT.base = JSON.stringify(catCollect());
  catShowErrors({});
}

function catShowErrors(errors) {
  ['currencies'].concat(CAT_CLASSES).forEach(function (c) {
    $('cat-err-' + c).textContent = errors[c] || '';
  });
}

var catBusy = false;
// The catalog changes rarely and by hand; two seconds notices another window's save.
var pollCatalog = registerPoll('settings', 2000, function () {
  if (catBusy) return;
  catBusy = true;
  api().catalog_state().then(function (live) {
    catBusy = false;
    CAT.live = live;
    var key = JSON.stringify(live);
    if (refillDue(CAT, catDirty, key)) {
      catFill(live);
      CAT.serverKey = key;
    }
    renderCatButtons();
  }, function () { catBusy = false; });
});

function renderCatButtons() {
  renderSaveButtons();
}

function catSaveFlow() {
  saveForm({
    store: CAT,
    render: renderCatButtons,
    showErrors: catShowErrors,
    repoll: pollCatalog,
    repollOnRefusal: true,
    call: function () {
      var held = catCollect();
      return api().catalog_save(held.currencies, held.classes);
    }
  });
}

var cfgCheckTimer = null;
function cfgChanged() {
  cfgShowErrors({});
  clearTimeout(cfgCheckTimer);
  cfgCheckTimer = setTimeout(function () {
    if (S.page !== 'settings' || !C.live) return;
    api().settings_check(cfgCollect()).then(function (r) {
      cfgShowErrors(r.errors || {});
      var parts = [];
      if (r.changes) parts.push('Saves: ' + r.changes);
      if (C.live && segValue('cfg-profile-mode') !== C.live.profileMode) {
        parts.push(segValue('cfg-profile-mode') === 'trading'
          ? 'this profile becomes direct trading'
          : 'this profile goes back to copying a master');
      }
      if (catDirty()) parts.push('the symbol catalog saves too — shared by every profile');
      if (r.goesLive) parts.push('going live asks you to type LIVE');
      $('cfg-changes').textContent = parts.join(' · ');
    });
  }, 250);
}

function saveSettingsFlow(typed) {
  saveForm({
    store: C,
    render: renderSettings,
    showErrors: cfgShowErrors,
    repoll: pollSettings,
    needLive: cfgGoLiveModal,
    saved: function () { cfgGen++; },
    call: function () {
      return api().settings_save(cfgCollect(), segValue('cfg-profile-mode'),
        typed === undefined ? null : typed);
    }
  });
}

function cfgGoLiveModal(r) {
  var body = document.createElement('div');
  var p1 = document.createElement('p');
  p1.textContent = 'Live, every trade the master opens is sent as a real order '
    + (r.slaves && r.slaves.length
      ? 'to each connected slave (' + r.slaves.join(', ') + ')'
      : 'to each slave, once there are some')
    + ': opens, closes, and stop or target moves. A slave on a real-money account stays '
    + 'held back unless live trading is allowed on it.';
  body.appendChild(p1);
  var p2 = document.createElement('p');
  p2.textContent = 'Copying is halted, and stays halted: nothing is sent until you resume '
    + 'it. Going back to a dry run is one choice in these settings.';
  body.appendChild(p2);
  typedLiveModal({
    title: 'Send real orders?',
    body: body,
    confirm: 'Go live',
    label: 'Type LIVE to switch',
    onConfirm: function (word) { saveSettingsFlow(word); }
  });
}

function saveAllFlow() {
  // One click saves the page. Two stores sit on it — the profile's settings and the
  // machine-wide symbol catalog — and each lands whole on its own call; the catalog's
  // goes out only when its fields hold edits, so a plain settings save never touches
  // what every other profile shares.
  var cat = catDirty();
  if (cat) catSaveFlow();
  if (!cat || cfgDirty()) saveSettingsFlow();
}

function revertSettingsFlow() {
  if (C.saving || CAT.saving) return;
  if (!C.live && !CAT.live) return;
  if (C.live) cfgFill(C.live);
  if (CAT.live) catFill(CAT.live);
  toast('Put back as saved.', '');
}

// --- the terminal detail page ----------------------------------------------------------
// One terminal's own page, opened by clicking its card on Terminals: the TUI s form for a
// slave, the m form for the master. What a value means and that an edit keeps open copies
// are the bridge's; this fills fields, asks as they change (the worked example comes back
// with each check), and refills from the engine only while the form holds no edits.
var D = {
  tid: '',
  tab: 'overview', // which tab is up: 'overview' (the TUI enter page), 'account' or 'settings'
  live: null,
  ov: null,        // last terminal_overview_state() answer
  ovDrawn: '',     // what the overview was last built from, so a quiet poll redraws nothing
  base: null,      // what the fields were last filled from, as a key; null forces a refill
  serverKey: '',
  gen: 0,          // bumped when a save lands, so a stale in-flight poll answer is re-asked
  saving: false
};

var TD_INPUTS = ['risk_percent', 'risk_cash', 'commission_per_lot_round_turn',
  'slippage_buffer_points', 'max_lot', 'max_deviation_points', 'no_stop_lot_multiple',
  'rr_override', 'breakeven_trigger_r', 'breakeven_book_percent', 'symbol_prefix',
  'symbol_suffix', 'symbol_map', 'symbol_whitelist', 'symbol_blacklist'];
var TD_TICKS = ['master_manages', 'copy_pending', 'pending_fallback', 'tp_net_rr'];
var TD_SLIDERS = ['risk_percent', 'breakeven_trigger_r', 'breakeven_book_percent'];
var TD_ERRS = TD_INPUTS.concat(TD_TICKS,
  ['sizing_mode', 'invert', 'no_stop_policy', 'breakeven_mode']);
var TD_M_INPUTS = ['breakeven_trigger_r', 'breakeven_book_percent',
  'symbol_prefix', 'symbol_suffix'];
var TD_M_SLIDERS = ['breakeven_trigger_r', 'breakeven_book_percent'];
var TD_M_ERRS = TD_M_INPUTS.concat(['management', 'breakeven_mode']);

function openTerminalDetail(tid, tab, focusTicket) {
  D.tid = tid;
  D.live = null;
  D.ov = null;
  D.ovDrawn = '';
  D.base = null;
  D.serverKey = '';
  // A ticket to pick out of the positions table on arrival — the book's copy links
  // carry the slave's own ticket, and the row flashes once, exactly as a new row does.
  D.focusTicket = focusTicket || 0;
  tdShowTab(tab || 'overview', true);
  showPage('tdetail');
}

function tdShowTab(name, opening) {
  D.tab = name;
  $('td-tab-overview').setAttribute('aria-selected', String(name === 'overview'));
  $('td-tab-account').setAttribute('aria-selected', String(name === 'account'));
  $('td-tab-settings').setAttribute('aria-selected', String(name === 'settings'));
  $('td-overview').hidden = name !== 'overview';
  $('td-account').hidden = name !== 'account';
  $('td-settings').hidden = name !== 'settings';
  // The copy-settings-from dropdown belongs to the form; renderTdetail brings it back.
  if (name !== 'settings') $('td-copyfrom').hidden = true;
  D.ovDrawn = '';
  AH.drawn = '';
  if (!opening) pollTdetail();
}

// --- the Account tab: everything the ACCOUNT itself carries, set from this one page ---
// Name, prop designation, guard rules, rotation membership. The Guards, Prop and
// Rotation pages stay the fleet-wide ledgers of the same facts; the guard flows they
// share are routed here through gx().
var AH = { live: null, drawn: '' };

function aact(promise) {
  pageAct(promise, AH, pollTdetail);
}

function aactMessages(promise) {
  // A facts save says several things (marked, copied rules, copied settings), each
  // its own toast — the settings save's way, aimed at this page's poll.
  promise.then(function (r) {
    if (r.messages) {
      r.messages.forEach(function (m) {
        toast(m.text, m.tone, m.tone === 'warn' || m.tone === 'bad' ? 9000 : 4500);
      });
    } else if (r.message) {
      toast(r.message, r.ok ? 'ok' : 'bad');
    }
    AH.drawn = '';
    pollTdetail();
  }, function () {
    toast('The engine did not answer; try again.', 'bad');
  });
}

function hubBtn(label, fn, disabled) {
  var b = document.createElement('button');
  b.type = 'button';
  b.className = 'plain-btn';
  b.textContent = label;
  b.disabled = !!disabled;
  b.addEventListener('click', fn);
  return b;
}

function renderAccountHub() {
  var live = AH.live;
  if (!live) return;
  var key = JSON.stringify(live);
  if (key === AH.drawn) return;
  AH.drawn = key;

  var none = !live.key;
  $('ah-none').hidden = !none;
  $('ah-grid').hidden = none;
  $('ah-guards-panel').hidden = none || !live.guards;
  $('ah-owned').hidden = none || !live.ownedBy;
  if (none) return;
  var readOnly = !!live.ownedBy;
  if (readOnly) {
    $('ah-owned').textContent = 'owned by profile ‘' + live.ownedBy
      + '’ — read-only here: everything below can be read, not changed';
  }

  $('ah-key').textContent = live.key;
  var nameInput = $('ah-name');
  if (document.activeElement !== nameInput) nameInput.value = live.accountName || '';
  nameInput.placeholder = live.key;
  nameInput.disabled = readOnly;
  $('ah-name-save').disabled = readOnly;

  renderHubFacts(live, readOnly);
  renderHubRotation(live, readOnly);
  if (live.guards) renderHubGuards(live.guards, readOnly);
  else $('ah-g-initial').disabled = true;
}

// The merged card's pending edits: what the person picked but has not saved. Phase and
// continues live here (buttons hold no typing); company and fee live in their inputs,
// guarded by dirty flags so a poll redraw never refills over typing.
var AHF = { key: null, phase: null, cont: undefined, contPicked: false,
  companyDirty: false, feeDirty: false };

function ahfReset(key) {
  AHF.key = key;
  AHF.phase = null;
  AHF.cont = undefined;
  AHF.contPicked = false;
  AHF.companyDirty = false;
  AHF.feeDirty = false;
  var copyTick = $('ah-copy-settings');
  if (copyTick) copyTick.checked = true;
}

function ahfCont(p) {
  // The continues shown: the pick (an account), the clear (null), else what is saved.
  if (AHF.cont !== undefined) return AHF.cont;
  return p.continues;
}

function renderHubFacts(live, readOnly) {
  var p = live.prop;
  if (AHF.key !== live.key) ahfReset(live.key);
  var tick = $('ah-isprop');
  tick.checked = !!p.isProp;
  tick.disabled = readOnly;
  $('ah-facts-form').hidden = !p.isProp;
  var kept = $('ah-kept');
  kept.hidden = !(!p.isProp && p.kept);
  if (!kept.hidden) {
    var bits = [];
    if (p.company) bits.push(p.company);
    if (p.phase) bits.push(phaseWord(p.phase));
    if (p.feePaid) bits.push(money(p.feePaid) + ' fee');
    if (p.continues) bits.push('continues ' + p.continues.name);
    $('ah-kept-said').textContent = 'Prop details kept — ' + bits.join(' · ')
      + '. The binner ignores them while the switch is off.';
    $('ah-forget').disabled = readOnly;
  }
  if (!p.isProp) return;
  var company = $('ah-company');
  if (!AHF.companyDirty && document.activeElement !== company) company.value = p.company || '';
  company.disabled = readOnly;
  var fee = $('ah-fee');
  if (!AHF.feeDirty && document.activeElement !== fee) {
    fee.value = p.feePaid === null || p.feePaid === undefined ? '' : String(p.feePaid);
  }
  fee.disabled = readOnly;
  // The phase seg: four fixed choices flat, the armed one the choice — a pending pick
  // beats the saved value until Save details lands it.
  var chosen = AHF.phase !== null ? AHF.phase : String(p.phase || 1);
  var seg = $('ah-phase');
  seg.textContent = '';
  var btns = [];
  phaseChoices().forEach(function (c) {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'row-btn' + (c[0] === chosen ? ' armed' : '');
    b.setAttribute('aria-pressed', String(c[0] === chosen));
    b.textContent = c[1];
    b.disabled = readOnly;
    b.addEventListener('click', function () {
      AHF.phase = c[0];
      btns.forEach(function (x) {
        x.className = 'row-btn' + (x === b ? ' armed' : '');
        x.setAttribute('aria-pressed', String(x === b));
      });
    });
    btns.push(b);
    seg.appendChild(b);
  });
  var cont = ahfCont(p);
  $('ah-cont').textContent = cont
    ? cont.name + (cont.phase ? ' · ' + phaseWord(cont.phase) : '')
    : 'None — pick the login this carries on from…';
  $('ah-cont').disabled = readOnly;
  $('ah-cont-clear').hidden = !cont;
  $('ah-cont-clear').disabled = readOnly;
  var note = $('ah-cont-note');
  if (AHF.contPicked && cont) {
    note.textContent = 'Saving copies ' + cont.name + '’s guard rules and initial '
      + 'balance here once; they diverge freely after.';
    note.className = 'field-note blue';
  } else {
    note.textContent = 'The login this one carries on from — optional. Lineage shows '
      + 'on the Prop page.';
    note.className = 'field-note muted';
  }
  $('ah-copy-wrap').hidden = !(AHF.contPicked && cont);
  $('ah-copy-settings').disabled = readOnly;
  $('ah-facts-save').disabled = readOnly;
}

// --- the company suggestions ---------------------------------------------------------
// Companies already entered anywhere on the machine, offered under the field as the
// person types — the symbol search's dropdown, filtered client-side from the hub
// state — so the same firm never ends up two spellings apart. Free text stays free.
var CD = { sel: -1, items: [] };

function companySuggest() {
  var live = AH.live;
  var input = $('ah-company');
  if (!live || !live.prop || input.disabled) { companyDropHide(); return; }
  var typed = input.value.trim().toLowerCase();
  var names = (live.prop.companies || []).filter(function (c) {
    var low = c.toLowerCase();
    return low !== typed && (!typed || low.indexOf(typed) >= 0);
  });
  names.sort(function (a, b) {
    // Prefix matches first, the symbol search's order.
    var ap = a.toLowerCase().indexOf(typed) === 0 ? 0 : 1;
    var bp = b.toLowerCase().indexOf(typed) === 0 ? 0 : 1;
    return ap - bp || a.toLowerCase().localeCompare(b.toLowerCase());
  });
  CD.sel = -1;
  CD.items = names;
  var drop = $('ah-company-drop');
  drop.textContent = '';
  if (!names.length) { companyDropHide(); return; }
  names.forEach(function (name) {
    var b = document.createElement('button');
    b.type = 'button';
    b.setAttribute('role', 'option');
    b.textContent = name;
    b.addEventListener('click', function () { companyPick(name); });
    drop.appendChild(b);
  });
  drop.hidden = false;
  $('ah-company').setAttribute('aria-expanded', 'true');
}

function companyDropHide() {
  CD.sel = -1;
  CD.items = [];
  $('ah-company-drop').hidden = true;
  $('ah-company').setAttribute('aria-expanded', 'false');
}

function companyPick(name) {
  $('ah-company').value = name;
  AHF.companyDirty = true;
  companyDropHide();
}

function companyDropKey(ev) {
  if ($('ah-company-drop').hidden) return;
  if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
    ev.preventDefault();
    var step = ev.key === 'ArrowDown' ? 1 : -1;
    CD.sel = (CD.sel + step + CD.items.length) % CD.items.length;
    var kids = $('ah-company-drop').children;
    for (var i = 0; i < kids.length; i++) kids[i].classList.toggle('sel', i === CD.sel);
    if (kids[CD.sel]) kids[CD.sel].scrollIntoView({ block: 'nearest' });
  } else if (ev.key === 'Enter' && CD.sel >= 0) {
    ev.preventDefault();
    companyPick(CD.items[CD.sel]);
  } else if (ev.key === 'Escape') {
    companyDropHide();
  }
}

function hubContPick() {
  var live = AH.live;
  if (!live || !live.key) return;
  var options = live.prop.choices.map(function (a) {
    return {
      label: a.name,
      sub: (a.key === a.name ? '' : a.key)
        + (a.phase ? (a.key === a.name ? '' : ' · ') + phaseWord(a.phase) : ''),
      fn: function () {
        AHF.cont = a;
        AHF.contPicked = true;
        // Picking a predecessor presets the phase one past its own — only while the
        // phase has not been touched; a person's pick is never overwritten.
        if (AHF.phase === null && a.phase) AHF.phase = String(Math.min(4, a.phase + 1));
        AH.drawn = '';
        renderAccountHub();
      }
    };
  });
  if (!options.length) {
    toast('No other account to pick: the copier only knows this one.', 'bad');
    return;
  }
  pickModal('This account carries on from…', options, 'search name, account id, server…');
}

function hubFactsSave() {
  var live = AH.live;
  if (!live || !live.key) return;
  var p = live.prop;
  var cont = ahfCont(p);
  var chosen = AHF.phase !== null ? AHF.phase : String(p.phase || 1);
  var copyRules = !!(AHF.contPicked && cont);
  aactMessages(api().prop_facts_save(live.key, true, $('ah-company').value,
    $('ah-fee').value, chosen, cont ? cont.key : '', copyRules,
    copyRules && $('ah-copy-settings').checked));
  ahfReset(live.key);
}

function hubPropToggle() {
  // The switch commits the designation on the spot, the stored details riding along
  // untouched — off keeps them, exactly as the card then says.
  var live = AH.live;
  if (!live || !live.key) return;
  var p = live.prop;
  var on = $('ah-isprop').checked;
  ahfReset(live.key);
  aactMessages(api().prop_facts_save(live.key, on, p.company || '',
    p.feePaid === null || p.feePaid === undefined ? '' : String(p.feePaid),
    p.phase ? String(p.phase) : '', p.continues ? p.continues.key : '', false, false));
}

function hubForgetFlow() {
  var live = AH.live;
  if (!live || !live.key) return;
  confirmModal('Forget the prop details?',
    'Company, phase, fee and the carried-on-from link are cleared for '
    + (live.accountName || live.key) + '. Guard rules are untouched — they are the '
    + 'account’s own.',
    'Forget them', true,
    function () { aact(api().prop_forget(live.key)); });
}

function renderHubRotation(live, readOnly) {
  var box = $('ah-rot');
  box.textContent = '';
  var r = live.rotation;
  if (r.bin) {
    var state = r.bin.live ? ' — the live bin'
      : r.bin.resting ? ' — resting'
      : r.rotationOn ? '' : ' — rotation not started';
    box.appendChild(cardLine('', 'In bin ‘' + r.bin.name + '’' + state + '.'));
    var go = document.createElement('button');
    go.type = 'button';
    go.className = 'linklike';
    go.textContent = 'Arranged on the Rotation page';
    go.addEventListener('click', function () { showPage('bins'); });
    box.appendChild(go);
    return;
  }
  var j = r.joining;
  if (j) {
    if (j.bin) {
      box.appendChild(cardLine('', 'Joining ‘' + j.bin + '’ at its next flat moment.'));
      box.appendChild(cardLine('field-note muted',
        'The join lands once its book is flat and a short grace has passed. '
        + 'Dismiss keeps it out and unticks the flag.'));
    } else {
      box.appendChild(cardLine('', 'Flagged — waiting: '
        + (j.note || 'no feasible bin yet') + '.'));
      box.appendChild(cardLine('field-note muted',
        'It joins by itself the moment a fitting bin exists. '
        + 'Dismiss keeps it out and unticks the flag.'));
    }
    var jacts = document.createElement('div');
    jacts.className = 'ah-acts';
    jacts.appendChild(hubBtn('Dismiss', function () {
      aact(api().bins_dismiss_join(live.key));
    }, readOnly));
    box.appendChild(jacts);
    return;
  }
  var wrap = document.createElement('div');
  wrap.className = 'tick-wrap';
  var tick = document.createElement('input');
  tick.type = 'checkbox';
  tick.id = 'ah-pool';
  tick.checked = !!r.pool;
  tick.disabled = readOnly;
  var label = document.createElement('label');
  label.className = 'flabel';
  label.setAttribute('for', 'ah-pool');
  label.textContent = 'Joins the rotation';
  wrap.appendChild(tick);
  wrap.appendChild(label);
  box.appendChild(wrap);
  box.appendChild(cardLine('field-note muted',
    'With bins standing, ticking this places the account and it joins at its next '
    + 'flat moment — a short window to dismiss. Before any bins exist, Set up bins… '
    + 'on the Rotation page pre-picks flagged accounts.'));
  tick.addEventListener('change', function () {
    aact(api().bins_pool(live.key, tick.checked));
  });
}

function renderHubGuards(g, readOnly) {
  var initial = $('ah-g-initial');
  if (document.activeElement !== initial) {
    initial.value = g.initialBalance === null || g.initialBalance === undefined
      ? '' : String(g.initialBalance);
  }
  initial.disabled = !g.hasAccount || readOnly;
  $('ah-g-all').checked = !!g.enabled;
  $('ah-g-all').disabled = readOnly;
  $('ah-g-add').disabled = readOnly;
  $('ah-g-templates').disabled = readOnly;
  $('ah-g-copy').disabled = readOnly;
  var notes = [];
  if (!g.enabled) notes.push('ALL OFF — every rule is ignored until All on is ticked again');
  if (!g.isSlave) {
    notes.push('not copying as a slave yet — the rules stay with the account and act from '
      + 'its first copied trade');
  }
  $('ah-g-note').textContent = notes.join(' · ');
  $('ah-g-note').hidden = !notes.length;
  var rows = $('ah-g-rows');
  rows.textContent = '';
  g.rules.forEach(function (r) { rows.appendChild(hubRuleRow(r, readOnly)); });
  $('ah-g-empty').hidden = g.rules.length > 0;
}

function hubRuleRow(r, readOnly) {
  // The Guards page's row, without its selection-and-footer model: clicking the row
  // opens the rule's form, the row's own small buttons do the rest.
  var row = document.createElement('div');
  row.setAttribute('role', 'row');
  row.className = 'grule' + (r.latched ? ' latched' : '') + (r.enabled ? '' : ' off');

  var title = document.createElement('span');
  title.setAttribute('role', 'cell');
  title.className = 'grule-title';
  title.textContent = r.title;
  if (!r.enabled) title.appendChild(cardLine('cell-sub muted', 'off'));
  else if (r.latched) title.appendChild(cardLine('pill red', 'HELD'));
  row.appendChild(title);

  var limit = document.createElement('span');
  limit.setAttribute('role', 'cell');
  limit.className = 'mono grule-limit';
  limit.textContent = r.limitText || '—';
  if (r.basis) limit.appendChild(cardLine('cell-sub muted', r.basis));
  row.appendChild(limit);

  row.appendChild(guardUsedCell(r));

  var breach = document.createElement('span');
  breach.setAttribute('role', 'cell');
  breach.textContent = r.onBreach || '—';
  if (r.actAt !== null && r.actAt !== undefined) {
    breach.appendChild(cardLine('cell-sub muted', 'at ' + Math.round(r.actAt * 100) + '% of it'));
  }
  row.appendChild(breach);

  var last = document.createElement('span');
  last.setAttribute('role', 'cell');
  last.className = 'grule-last';
  if (r.last) {
    var head = document.createElement('span');
    head.className = 'cell-line';
    head.appendChild(cardLine('muted', r.last.when + (r.last.ticket ? ' ' + r.last.ticket : '')));
    head.appendChild(cardLine('gact-act ' + actionTone(r.last.action), r.last.action));
    last.appendChild(head);
    if (r.last.detail) last.appendChild(cardLine('cell-sub muted', r.last.detail));
  } else {
    last.appendChild(cardLine('muted', 'nothing yet'));
  }
  if (!readOnly) {
    var tools = document.createElement('span');
    tools.className = 'cell-line';
    if (r.latched) {
      var clear = document.createElement('button');
      clear.type = 'button';
      clear.className = 'row-btn';
      clear.textContent = 'Clear';
      clear.addEventListener('click', function (ev) {
        ev.stopPropagation();
        clearLatchFlow(r);
      });
      tools.appendChild(clear);
    }
    var flip = document.createElement('button');
    flip.type = 'button';
    flip.className = 'row-btn';
    flip.textContent = r.enabled ? 'Off' : 'On';
    flip.addEventListener('click', function (ev) {
      ev.stopPropagation();
      aact(api().guard_toggle_rule(D.tid, r.id));
    });
    tools.appendChild(flip);
    var rm = document.createElement('button');
    rm.type = 'button';
    rm.className = 'row-btn';
    rm.textContent = 'Remove';
    rm.addEventListener('click', function (ev) {
      ev.stopPropagation();
      removeRuleFlow(r);
    });
    tools.appendChild(rm);
    last.appendChild(tools);
  }
  row.appendChild(last);

  if (!readOnly) {
    row.addEventListener('click', function () { openRuleForm(r.type, r.id); });
  }
  return row;
}

function tdIsSlave() { return D.live && D.live.role === 'slave'; }

function tdCollect() {
  var raw = {};
  TD_INPUTS.forEach(function (n) { raw[n] = $('td-f-' + n).value; });
  TD_TICKS.forEach(function (n) { raw[n] = $('td-f-' + n).checked; });
  raw.sizing_mode = segValue('td-f-sizing_mode');
  raw.no_stop_policy = segValue('td-f-no_stop_policy');
  raw.breakeven_mode = segValue('td-f-breakeven_mode');
  raw.invert = segValue('td-f-invert') === 'opposite';
  return raw;
}

function tdmCollect() {
  var raw = {};
  TD_M_INPUTS.forEach(function (n) { raw[n] = $('td-m-' + n).value; });
  raw.management = segValue('td-m-management');
  raw.breakeven_mode = segValue('td-m-breakeven_mode');
  return raw;
}

function tdKeyNow() {
  if (!D.live) return '';
  return JSON.stringify(tdIsSlave() ? tdCollect() : tdmCollect());
}

function tdDirty() {
  return D.base !== null && tdKeyNow() !== D.base;
}

function tdSlider(prefix, name) {
  // The slider is the coarse hand on the text box's value; the box stays the truth.
  // A value typed past the slider's usual range stretches the range to hold it, so the
  // thumb always sits at the real value and sliding back starts from there — never a
  // jump from what was typed down to a pegged maximum. Back inside, the range snaps back.
  var slider = $(prefix + 'sl-' + name);
  var v = parseFloat($(prefix + (prefix === 'td-m-' ? '' : 'f-') + name).value);
  if (!isFinite(v)) return;
  if (!slider.dataset.max) {
    slider.dataset.max = slider.max;
    slider.dataset.min = slider.min;
  }
  slider.max = String(Math.max(parseFloat(slider.dataset.max), v));
  slider.min = String(Math.min(parseFloat(slider.dataset.min), Math.max(v, 0)));
  slider.value = String(v);
}

function tdFillSlave(live) {
  var v = live.values;
  TD_INPUTS.forEach(function (n) { $('td-f-' + n).value = String(v[n]); });
  TD_TICKS.forEach(function (n) { $('td-f-' + n).checked = !!v[n]; });
  setSeg('td-f-sizing_mode', v.sizing_mode);
  setSeg('td-f-no_stop_policy', v.no_stop_policy);
  setSeg('td-f-breakeven_mode', v.breakeven_mode);
  setSeg('td-f-invert', v.invert ? 'opposite' : 'same');
  TD_SLIDERS.forEach(function (n) { tdSlider('td-', n); });
}

function tdFillMaster(live) {
  var v = live.values;
  TD_M_INPUTS.forEach(function (n) { $('td-m-' + n).value = String(v[n]); });
  setSeg('td-m-management', v.management);
  setSeg('td-m-breakeven_mode', v.breakeven_mode);
  TD_M_SLIDERS.forEach(function (n) { tdSlider('td-m-', n); });
}

function tdFill(live) {
  if (live.role === 'slave') tdFillSlave(live);
  else if (live.role === 'master') tdFillMaster(live);
  D.base = tdKeyNow();
  D.serverKey = JSON.stringify(live.values || null);
  tdShowErrors({});
  $('td-changes').textContent = '';
  $('td-m-changes').textContent = '';
  tdShowParts();
}

function tdShowErrors(errors) {
  TD_ERRS.forEach(function (n) {
    var el = $('td-err-' + n);
    if (el) el.textContent = errors[n] || '';
  });
  TD_M_ERRS.forEach(function (n) {
    var el = $('td-m-err-' + n);
    if (el) el.textContent = errors[n] || '';
  });
  $('td-err-general').textContent = errors[''] || '';
  $('td-m-err-general').textContent = errors[''] || '';
}

function tdShowParts() {
  var live = D.live;
  if (!live) return;
  if (live.role === 'slave') {
    var percent = segValue('td-f-sizing_mode') === 'percent_of_balance';
    $('td-risk-field').hidden = !percent;
    $('td-cash-field').hidden = percent;
    $('td-multiple-field').hidden = segValue('td-f-no_stop_policy') !== 'lot_multiple';
    var be = segValue('td-f-breakeven_mode') === 'r';
    $('td-trigger-field').hidden = !be;
    $('td-book-field').hidden = !be;
    // Both gates open — the master set to manage and this slave letting it — grey the
    // slave's own breakeven and say why, the TUI form's own behaviour.
    var managed = !!live.masterSays && $('td-f-master_manages').checked;
    $('td-follow-note').hidden = !!live.masterSays;
    $('td-be-note').hidden = !managed;
    ['td-f-breakeven_mode', 'td-trigger-field', 'td-book-field'].forEach(function (id) {
      $(id).classList.toggle('td-disabled', managed);
    });
  } else if (live.role === 'master') {
    var on = segValue('td-m-breakeven_mode') === 'r';
    $('td-m-trigger-field').hidden = !on;
    $('td-m-book-field').hidden = !on;
    $('td-m-mgmt-says').textContent = segValue('td-m-management') === 'master'
      ? 'Slaves follow the master’s stop and target moves and partial closes, and their '
        + 'own breakeven is off. A slave can still keep its own trades, on its settings. '
        + 'Applies to trades opened from now on.'
      : 'Slaves copy only opens and closes, then manage the trade themselves with their own '
        + 'breakeven and booking; the master’s stop moves and partial closes are not '
        + 'copied. Applies to trades opened from now on.';
    var says = $('td-m-be-says');
    says.className = 'field-note muted';
    if (!on) {
      says.textContent = 'Off: the master is only read from.';
    } else {
      says.textContent = 'The copier will trade the master: once a trade is that far in '
        + 'profit it moves its stop past entry by the trade’s commission (doubled for '
        + 'the way out), once and never looser, and closes the share above. Only while '
        + 'copying is live.';
      if (live.accountKind !== 'demo' && !(live.card && live.card.allowLive)) {
        says.className = 'field-note red';
        says.textContent += ' This master is not known to be a demo account, so its worker '
          + 'refuses to trade it until live trading is allowed on it.';
      }
    }
  }
}

function tdRenderExample(ex) {
  if (!ex) return;
  $('td-ex-lead').textContent = ex.lead || '';
  var working = $('td-ex-working');
  working.textContent = ex.working || '';
  if (ex.result) {
    var r = document.createElement('span');
    r.className = 'ex-result';
    r.textContent = ' ' + ex.result;
    working.appendChild(r);
  }
  $('td-ex-note').textContent = ex.note || '';
}

function tdRenderSymex(rows) {
  if (!rows) return;
  var out = $('td-m-symex');
  out.textContent = '';
  rows.forEach(function (row, i) {
    if (i) out.appendChild(cardLine('muted', '  ·  '));
    out.appendChild(cardLine('', row.symbol));
    if (row.plain !== row.symbol) {
      out.appendChild(cardLine('muted', ' → '));
      out.appendChild(cardLine('green', row.plain));
    } else {
      out.appendChild(cardLine('muted', ' as it is'));
    }
  });
}

// --- the detail page's Overview tab ---------------------------------------------------
// The TUI enter page: three ruled columns — the ACCOUNT, the RULE it is copied by (on the
// master: the slaves it feeds), and how COPYING has gone this session — then the open
// positions and resting orders. The bridge sends words and tones for anything worded and
// raw numbers for anything the page formats (money, prices, R). Display only, end to end.

function ovRow(label, value, tone) {
  var row = document.createElement('div');
  row.className = 'ov-row';
  var l = document.createElement('span');
  l.className = 'ov-label';
  l.textContent = label;
  row.appendChild(l);
  var v = document.createElement('span');
  v.className = 'ov-value' + (tone ? ' ' + tone : '');
  if (value && value.nodeType) v.appendChild(value);
  else v.textContent = value;
  row.appendChild(v);
  return row;
}

function ovThousands(v) {
  return Math.round(v).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ' ');
}

function ovPrice(v, digits) { return v ? v.toFixed(digits) : '—'; }

function ovLots(v) { return String(parseFloat(v.toFixed(8))); }

function ovGauge(a) {
  var wrap = document.createElement('span');
  wrap.className = 'pop-gauge';
  var bar = document.createElement('span');
  bar.className = 'mbar';
  var fill = document.createElement('span');
  var tier = { good: 'blue', warning: 'yellow', serious: 'red', critical: 'red' }[a.levelTier] || 'muted';
  fill.className = 'mbar-fill ' + tier;
  fill.style.width = a.usedFraction === null || a.usedFraction === undefined
    ? '0%' : Math.min(100, Math.round(a.usedFraction * 100)) + '%';
  bar.appendChild(fill);
  wrap.appendChild(bar);
  wrap.appendChild(document.createTextNode(a.usedFraction === null || a.usedFraction === undefined
    ? '—' : Math.round(a.usedFraction * 100) + '%'));
  return wrap;
}

function renderOvBand(live) {
  var c = live.card || {};
  $('ov-equity').textContent = c.equity === null || c.equity === undefined ? '—' : money(c.equity);
  var pl = c.floatingPl;
  var f = $('ov-floating');
  f.textContent = (pl === null || pl === undefined ? '—' : (pl >= 0 ? '+' : '') + money(pl))
    + ' floating';
  f.className = 'mono small ' + (pl > 0 ? 'green' : pl < 0 ? 'red' : 'muted');
  var conn = [];
  if (live.connected) conn.push('connected ' + live.connected);
  if (live.ping) conn.push('ping ' + live.ping);
  $('ov-conn').textContent = conn.join(' · ');
  var acct = $('ov-acct');
  acct.textContent = '';
  var bits = [];
  if (c.login) bits.push({ text: String(c.login) });
  if (c.server) bits.push({ text: c.server });
  if (live.accountKind === 'demo') bits.push({ text: 'demo' });
  else if (live.accountKind === 'live-allowed' || live.accountKind === 'live-held') {
    bits.push({ text: 'LIVE', cls: 'red' });
  }
  if (live.leverage) bits.push({ text: '1:' + live.leverage });
  if (!bits.length) { acct.textContent = 'account not read yet'; return; }
  bits.forEach(function (b, i) {
    if (i) acct.appendChild(document.createTextNode(' · '));
    acct.appendChild(b.cls ? cardLine(b.cls, b.text) : document.createTextNode(b.text));
  });
}

function renderOvAccount(a) {
  var box = $('ov-account');
  box.textContent = '';
  if (!a) {
    box.appendChild(ovRow('Account', 'not connected yet', 'muted'));
    return;
  }
  box.appendChild(ovRow('Balance', money(a.balance)));
  box.appendChild(ovRow('Floating', a.floating === null ? '—' : money(a.floating),
    a.floating !== null && a.floating < 0 ? 'red' : ''));
  box.appendChild(ovRow('Equity', money(a.equity), 'strong'));
  box.appendChild(ovRow('Margin in use', money(a.margin)));
  box.appendChild(ovRow('Margin free', money(a.marginFree)));
  box.appendChild(ovRow('Margin used', ovGauge(a)));
  var tier = { good: 'blue', warning: 'yellow', serious: 'red', critical: 'red' }[a.levelTier] || 'muted';
  if (a.levelPct === null || a.levelPct === undefined) {
    box.appendChild(ovRow('Margin level', a.noMargin ? 'no margin in use' : '—', 'muted'));
  } else {
    box.appendChild(ovRow('Margin level', ovThousands(a.levelPct) + '%', tier));
  }
}

function renderOvMiddle(live) {
  var box = $('ov-rule');
  box.textContent = '';
  var edit = $('ov-rule-edit');
  if (live.copiedTo) {
    $('ov-rule-title').textContent = 'Copied to';
    var n = live.copiedTo.slaves.length;
    $('ov-rule-right').textContent = n + ' slave' + (n === 1 ? '' : 's') + ' · ' + live.copiedTo.who;
    edit.hidden = true;
    if (!n) { box.appendChild(ovRow('', 'no slaves yet', 'muted')); return; }
    live.copiedTo.slaves.forEach(function (s) {
      var word = s.card
        ? stateWord(s.card, { copying: S.live ? S.live.copying : false, dryRun: live.dryRun })
        : { text: 'not connected', cls: 'muted' };
      box.appendChild(ovRow(s.name, word.text, word.cls));
    });
    return;
  }
  $('ov-rule-title').textContent = 'Rule';
  $('ov-rule-right').textContent = '';
  edit.hidden = live.role !== 'slave';
  (live.rule || []).forEach(function (r) {
    box.appendChild(ovRow(r.label, r.text, r.tone));
  });
}

function ovSpark(latencies) {
  var wrap = $('ov-spark-wrap');
  if (!latencies || latencies.length < 2) { wrap.hidden = true; return; }
  wrap.hidden = false;
  var max = Math.max.apply(null, latencies);
  var pts = latencies.map(function (v, i) {
    var x = i / (latencies.length - 1) * 100;
    var y = 34 - (max > 0 ? (v / max) * 30 : 0);
    return x.toFixed(2) + ',' + y.toFixed(2);
  }).join(' ');
  $('ov-spark').innerHTML = '<polyline fill="none" stroke="currentColor" stroke-width="1.5" '
    + 'vector-effect="non-scaling-stroke" points="' + pts + '"></polyline>';
}

function renderOvThird(live) {
  var box = $('ov-copying');
  box.textContent = '';
  var note = $('ov-copy-note');
  if (live.copying) {
    $('ov-copy-title').textContent = 'Copying';
    $('ov-copy-right').textContent = 'this session';
    live.copying.rows.forEach(function (r) { box.appendChild(ovRow(r.label, r.text, r.tone)); });
    note.hidden = true;
    ovSpark(live.copying.latencies);
  } else {
    $('ov-copy-title').textContent = 'Connection';
    $('ov-copy-right').textContent = 'this session';
    ((live.connection && live.connection.rows) || []).forEach(function (r) {
      box.appendChild(ovRow(r.label, r.text, r.tone));
    });
    note.textContent = live.connection ? live.connection.note : '';
    note.hidden = !live.connection;
    $('ov-spark-wrap').hidden = true;
  }
}

function ovCell(tr, text, cls) {
  var td = document.createElement('td');
  if (cls) td.className = cls;
  td.textContent = text;
  tr.appendChild(td);
  return td;
}

function ovHead(table, cols) {
  var thead = table.tHead;
  thead.textContent = '';
  var tr = document.createElement('tr');
  cols.forEach(function (c) {
    var th = document.createElement('th');
    th.textContent = c.label;
    if (c.num) th.className = 'num';
    tr.appendChild(th);
  });
  thead.appendChild(tr);
}

function renderOvPositions(live) {
  var p = live.positions;
  var slave = live.role === 'slave';
  var focusSeen = false;
  $('ov-pos-title').textContent = 'Positions'
    + (p ? (p.unreadable ? ' · could not be read' : ' · ' + p.rows.length) : '');
  $('ov-exposure').textContent = 'net exposure: ' + (p && p.exposure ? p.exposure : '—');
  var note = $('ov-pos-note');
  var scroll = $('ov-pos-scroll');
  if (!p || p.unreadable || !p.rows.length) {
    scroll.hidden = true;
    note.hidden = false;
    note.className = (p && p.unreadable ? 'red' : 'muted') + ' small';
    note.textContent = !p ? 'Not connected yet.'
      : p.unreadable ? 'The open positions could not be read.' : 'Nothing open.';
    return;
  }
  scroll.hidden = false;
  note.hidden = true;
  var cols = [
    { key: 'symbol', label: 'Symbol' },
    { key: 'side', label: 'Side' },
    { key: 'lots', label: 'Lots', num: true },
    { key: 'open', label: 'Open', num: true },
    { key: 'now', label: 'Now', num: true },
    { key: 'stop', label: 'Stop', num: true },
    { key: 'target', label: 'Target', num: true },
    { key: 'r', label: 'R', num: true },
    { key: 'swap', label: 'Swap', num: true },
    { key: 'pl', label: 'P/L', num: true }
  ];
  if (slave) cols.push({ key: 'be', label: 'Breakeven' });
  cols.push({ key: 'link', label: live.role === 'master' ? 'On slaves' : 'Copy of' });
  var table = $('ov-pos-table');
  ovHead(table, cols);
  var body = table.tBodies[0];
  body.textContent = '';
  p.rows.forEach(function (r) {
    var tr = document.createElement('tr');
    if (D.focusTicket && r.ticket === D.focusTicket) {
      tr.className = 'row-new';
      focusSeen = true;
    }
    ovCell(tr, r.symbol, 'sym');
    ovCell(tr, r.side, 'side-' + r.side);
    ovCell(tr, ovLots(r.lots), 'num');
    ovCell(tr, ovPrice(r.open, r.digits), 'num');
    ovCell(tr, r.now === null ? '—' : ovPrice(r.now, r.digits), 'num');
    ovCell(tr, ovPrice(r.sl, r.digits), 'num' + (r.sl ? (r.slHit ? ' red' : '') : ' muted'));
    ovCell(tr, ovPrice(r.tp, r.digits), 'num' + (r.tp ? (r.tpHit ? ' red' : '') : ' muted'));
    var rtd = document.createElement('td');
    rtd.className = 'num';
    if (r.rNow === null || r.rNow === undefined) {
      rtd.textContent = '—';
      rtd.classList.add('muted');
    } else {
      var rn = document.createElement('span');
      rn.className = r.rNow < 0 ? 'red' : r.rNow > 0 ? 'blue' : 'muted';
      rn.textContent = (r.rNow >= 0 ? '+' : '') + r.rNow.toFixed(2) + 'R';
      rtd.appendChild(rn);
      if (r.rTarget !== null && r.rTarget !== undefined) {
        var rt = document.createElement('span');
        rt.className = 'muted';
        rt.textContent = '/' + r.rTarget.toFixed(2) + 'R';
        rtd.appendChild(rt);
      }
    }
    tr.appendChild(rtd);
    ovCell(tr, r.swap === null ? '—' : money(r.swap), 'num muted');
    ovCell(tr, r.profit === null ? '—' : money(r.profit),
      'num' + (r.profit !== null && r.profit < 0 ? ' red' : ''));
    if (slave) {
      var be = r.breakeven;
      ovCell(tr, be ? be.text : '', be && be.tone ? be.tone : '');
    }
    tr.appendChild(ovLinkCell(r));
    body.appendChild(tr);
  });
  if (focusSeen) {
    var flashed = body.querySelector('tr.row-new');
    if (flashed && flashed.scrollIntoView) flashed.scrollIntoView({ block: 'nearest' });
  }
  // Once the table has drawn, the hunt is over either way: a later redraw must not
  // flash the row again, nor wait forever for a ticket that is not here.
  D.focusTicket = 0;
  if (p.total !== null && p.total !== undefined) {
    var totalRow = document.createElement('tr');
    totalRow.className = 'ov-total';
    cols.forEach(function (c) {
      if (c.key === 'symbol') ovCell(totalRow, 'Total', '');
      else if (c.key === 'pl') {
        ovCell(totalRow, money(p.total), 'num' + (p.total < 0 ? ' red' : ''));
      } else ovCell(totalRow, '', '');
    });
    body.appendChild(totalRow);
  }
}

function ovLinkCell(r) {
  // "Copy of #25": in a direct profile the #25 leads back to the Trading page's book,
  // the mirror of the book's copies menu leading here. A copy-mode profile's master
  // ticket lives in a real terminal, so there is nowhere in the app to jump to.
  var td = document.createElement('td');
  if (r.copyOf && S.live && S.live.direct) {
    var lk = document.createElement('button');
    lk.type = 'button';
    lk.className = 'linklike';
    lk.textContent = r.link.text;
    lk.dataset.tip = 'Back to this ticket on the Trading page';
    lk.addEventListener('click', function () { jumpToBook(r.copyOf); });
    td.appendChild(lk);
  } else {
    td.textContent = r.link.text;
    td.className = r.link.tone || '';
  }
  return td;
}

function renderOvOrders(live) {
  var o = live.orders;
  var panel = $('ov-ord-panel');
  if (!o || (!o.unreadable && !o.rows.length)) { panel.hidden = true; return; }
  panel.hidden = false;
  $('ov-ord-title').textContent = 'Resting orders' + (o.unreadable ? '' : ' · ' + o.rows.length);
  var note = $('ov-ord-note');
  var scroll = $('ov-ord-scroll');
  note.hidden = !o.unreadable;
  scroll.hidden = o.unreadable;
  if (o.unreadable) return;
  var slave = live.role === 'slave';
  var cols = [
    { key: 'symbol', label: 'Symbol' },
    { key: 'type', label: 'Type' },
    { key: 'lots', label: 'Lots', num: true },
    { key: 'price', label: 'Price', num: true }
  ];
  if (o.anyStopLimit) cols.push({ key: 'limit', label: 'Then limit', num: true });
  cols.push({ key: 'stop', label: 'Stop', num: true });
  cols.push({ key: 'target', label: 'Target', num: true });
  cols.push({ key: 'placed', label: 'Placed', num: true });
  if (slave) cols.push({ key: 'link', label: 'Copy of' });
  var table = $('ov-ord-table');
  ovHead(table, cols);
  var body = table.tBodies[0];
  body.textContent = '';
  o.rows.forEach(function (r) {
    var tr = document.createElement('tr');
    ovCell(tr, r.symbol, 'sym');
    ovCell(tr, r.kind, 'side-' + r.side);
    ovCell(tr, ovLots(r.lots), 'num');
    ovCell(tr, ovPrice(r.price, r.digits), 'num');
    if (o.anyStopLimit) {
      ovCell(tr, ovPrice(r.stopLimit, r.digits), 'num' + (r.stopLimit ? '' : ' muted'));
    }
    ovCell(tr, ovPrice(r.sl, r.digits), 'num' + (r.sl ? '' : ' muted'));
    ovCell(tr, ovPrice(r.tp, r.digits), 'num' + (r.tp ? '' : ' muted'));
    ovCell(tr, r.placed || '—', 'num muted');
    if (slave && r.link) tr.appendChild(ovLinkCell(r));
    body.appendChild(tr);
  });
}

function renderTdOverview(live) {
  // Redraw only when something changed, so a quiet poll leaves the DOM alone.
  var key = JSON.stringify(live) + '|' + (S.live ? S.live.copying : '');
  if (key === D.ovDrawn) return;
  D.ovDrawn = key;
  renderOvBand(live);
  renderOvAccount(live.account);
  renderOvMiddle(live);
  renderOvThird(live);
  renderOvPositions(live);
  renderOvOrders(live);
}

var tdetailBusy = false;
var pollTdetail = registerPoll('tdetail', 1000, function () {
  if (tdetailBusy || !D.tid) return;
  tdetailBusy = true;
  var tid = D.tid;
  if (D.tab === 'overview') {
    api().terminal_overview_state(tid).then(function (live) {
      tdetailBusy = false;
      if (S.page !== 'tdetail' || D.tab !== 'overview' || tid !== D.tid) return;
      if (!live.ok) {
        toast(live.message, 'bad');
        showPage('terminals');
        return;
      }
      D.ov = live;
      renderTdHead(live);
      renderTdOverview(live);
    }, function () { tdetailBusy = false; });
    return;
  }
  if (D.tab === 'account') {
    api().account_hub_state(tid).then(function (live) {
      tdetailBusy = false;
      if (S.page !== 'tdetail' || D.tab !== 'account' || tid !== D.tid) return;
      if (!live.ok) {
        toast(live.message, 'bad');
        showPage('terminals');
        return;
      }
      AH.live = live;
      $('td-name').textContent = live.name;
      renderAccountHub();
    }, function () { tdetailBusy = false; });
    return;
  }
  var gen = D.gen;
  api().terminal_detail_state(tid).then(function (live) {
    tdetailBusy = false;
    if (gen !== D.gen) { pollTdetail(); return; }
    if (tid !== D.tid || D.tab !== 'settings') return;
    if (!live.ok) {
      toast(live.message, 'bad');
      showPage('terminals');
      return;
    }
    D.live = live;
    renderTdetail();
  }, function () { tdetailBusy = false; });
});

var TD_KIND = {
  unread: { text: 'account not read yet', cls: 'small muted' },
  demo: { text: 'demo account', cls: 'small muted' },
  'live-allowed': { text: 'not a demo: live trading allowed', cls: 'small red' },
  'live-held': { text: 'not a demo: held back', cls: 'small red' }
};

function renderTdHead(live) {
  // The page header above the tabs: both tabs' answers carry the same fields.
  $('td-name').textContent = live.name;

  var word = live.card
    ? stateWord(live.card, { copying: S.live ? S.live.copying : false, dryRun: live.dryRun })
    : { text: 'not connected', cls: 'muted' };
  $('td-status').textContent = word.text;
  $('td-status').className = word.cls;
  var dotTone = word.cls === 'green' || word.cls === 'blue' ? 'green'
    : word.cls === 'yellow' ? 'yellow' : word.cls === 'muted' ? '' : 'red';
  $('td-dot').className = 'dot ' + dotTone;

  $('td-pill').textContent = live.dryRun ? 'DRY RUN' : 'LIVE';
  $('td-pill').className = 'pill ' + (live.dryRun ? 'yellow' : 'red');
  var kind = TD_KIND[live.accountKind] || TD_KIND.unread;
  $('td-kind').textContent = kind.text;
  $('td-kind').className = kind.cls;

  var guard = live.card && live.card.guard;
  var gl = $('td-guard-link');
  gl.hidden = !guard;
  if (guard) {
    gl.textContent = guard.rules + ' guard rule' + (guard.rules === 1 ? '' : 's')
      + (guard.text ? ' · ' + guard.text : '') + ' — Guards page →';
    gl.className = 'linklike small ' + (guard.tone || '');
  }
}

function renderTdetail() {
  var live = D.live;
  if (!live) return;
  renderTdHead(live);

  var tdNoRole = live.role !== 'slave' && live.role !== 'master';
  $('td-other').hidden = !tdNoRole;
  var tdLogin = $('td-login-btn');
  tdLogin.hidden = !(tdNoRole && live.card && live.card.canSwitch && !live.card.loggingIn);
  if (!tdLogin.hidden) {
    tdLogin.textContent = live.card.login
      ? 'Log in to a different account…' : 'Log in to an account…';
  }
  $('td-slave').hidden = live.role !== 'slave';
  $('td-master').hidden = live.role !== 'master';
  $('td-copyfrom').hidden = !(live.role === 'slave' && (live.copyFrom || []).length);

  if (live.role === 'slave') {
    var stake = $('td-stake');
    stake.textContent = live.stake ? live.stake.text : '';
    stake.className = (live.stake && live.stake.tone === 'red' ? 'red' : 'muted') + ' small';
    tdLiveCard(live);
  }

  var serverKey = JSON.stringify(live.values || null);
  if (refillDue(D, tdDirty, serverKey)) {
    tdFill(live);
    if (live.role === 'slave') tdRenderExample(live.example);
    else if (live.role === 'master') tdRenderSymex(live.symbolExample);
  }

  var save = live.role === 'master' ? $('td-m-save') : $('td-save');
  var revert = live.role === 'master' ? $('td-m-revert') : $('td-revert');
  if (live.lockedBy) {
    // Owned by another profile: the form shows the account's settings, nothing saves.
    save.textContent = 'Read-only — owned by profile ‘' + live.lockedBy + '’';
    save.disabled = true;
    revert.disabled = true;
  } else {
    save.textContent = D.saving ? 'Saving…' : 'Save';
    save.disabled = D.saving;
    revert.disabled = D.saving;
  }
}

function tdLiveCard(live) {
  var said = $('td-live-said');
  var btn = $('td-live-btn');
  var allowed = !!(live.card && live.card.allowLive);
  btn.hidden = true;
  if (allowed) {
    said.textContent = 'Live trading is allowed on this terminal: real orders are sent to '
      + 'it whenever copying is live, whatever its account is.';
    said.className = 'small red';
    btn.hidden = false;
    btn.textContent = 'Turn the override off';
    btn.className = 'plain-btn';
  } else if (live.accountKind === 'live-held') {
    said.textContent = 'Not a demo account: the demo-only guard holds its orders back.';
    said.className = 'small yellow';
    btn.hidden = false;
    btn.textContent = 'Allow live trading…';
    btn.className = 'danger-btn';
  } else if (live.accountKind === 'demo') {
    said.textContent = 'A demo account: orders go through, nothing real is at risk.';
    said.className = 'small muted';
  } else {
    said.textContent = 'The account has not been read yet, so the demo-only guard holds '
      + 'orders back for now.';
    said.className = 'small muted';
  }
}

var tdCheckTimer = null;
function tdChanged() {
  tdShowParts();
  clearTimeout(tdCheckTimer);
  tdCheckTimer = setTimeout(function () {
    if (S.page !== 'tdetail' || !D.live) return;
    var slave = tdIsSlave();
    api().terminal_settings_check(D.tid, slave ? tdCollect() : tdmCollect())
      .then(function (r) {
        tdShowErrors(r.errors || {});
        var line = r.changes ? 'Saves: ' + r.changes : '';
        $(slave ? 'td-changes' : 'td-m-changes').textContent = line;
        if (slave) tdRenderExample(r.example);
        else tdRenderSymex(r.symbolExample);
      });
  }, 250);
}

function saveTdetailFlow() {
  saveForm({
    store: D,
    render: renderTdetail,
    showErrors: tdShowErrors,
    repoll: pollTdetail,
    saved: function () { D.gen++; },
    call: function () {
      return api().terminal_settings_save(D.tid, tdIsSlave() ? tdCollect() : tdmCollect());
    }
  });
}

function revertTdetailFlow() {
  if (!D.live || D.saving) return;
  tdFill(D.live);
  if (tdIsSlave()) tdRenderExample(D.live.example);
  else if (D.live.role === 'master') tdRenderSymex(D.live.symbolExample);
  toast('Put back as saved.', '');
}

function tdCopyFromPicked(src) {
  api().terminal_settings_from(src.tid).then(function (r) {
    if (!r.ok) { toast(r.message, 'bad'); return; }
    var v = r.values;
    TD_INPUTS.forEach(function (n) {
      if (n in v) $('td-f-' + n).value = String(v[n]);
    });
    TD_TICKS.forEach(function (n) { if (n in v) $('td-f-' + n).checked = !!v[n]; });
    setSeg('td-f-sizing_mode', String(v.sizing_mode));
    setSeg('td-f-no_stop_policy', String(v.no_stop_policy));
    setSeg('td-f-breakeven_mode', String(v.breakeven_mode));
    setSeg('td-f-invert', v.invert ? 'opposite' : 'same');
    TD_SLIDERS.forEach(function (n) { tdSlider('td-', n); });
    tdChanged();
    toast('Filled from ' + r.name + '; its symbol prefix, suffix and renames are its '
      + 'broker’s, so this slave keeps its own. Nothing is saved yet.', '', 7000);
  }, function () { toast('The engine did not answer; try again.', 'bad'); });
}

// --- events --------------------------------------------------------------------------------
function closeDropdowns() {
  document.querySelectorAll('.dd-menu').forEach(function (m) { m.hidden = true; });
  document.querySelectorAll('.dd-btn').forEach(function (b) { b.setAttribute('aria-expanded', 'false'); });
}

function wireDropdown(id, onPick) {
  var root = $(id);
  var btn = root.querySelector('.dd-btn');
  var menu = root.querySelector('.dd-menu');
  btn.addEventListener('click', function (ev) {
    ev.stopPropagation();
    var opening = menu.hidden;
    closeDropdowns();
    menu.hidden = !opening;
    btn.setAttribute('aria-expanded', String(opening));
  });
  menu.addEventListener('click', function (ev) {
    var opt = ev.target.closest('button[role="option"]');
    if (!opt) return;
    onPick(opt.dataset.value);
    closeDropdowns();
  });
}

function onLevelTyped(which) {
  if (which === 'rr') {
    S.lastTouched = 'rr';
    rememberRr($('f-rr').value.trim());
  } else if (which === 'tp') {
    S.lastTouched = 'tp';
  }
  S.notice = '';
  renderTicket();
}

// --- the symbol search dropdown ------------------------------------------------------------
// The ticket's symbol field searches the feed broker's own catalog, which its worker pushes
// once per connection. Matches come back as clean base names — what every slave resolves
// from — prefix matches first. No catalog yet (feed still connecting) means no dropdown,
// and the field stays the free-text input it always was.
var SD = { gen: 0, sel: -1, items: [] };

function symbolSuggest() {
  var gen = ++SD.gen;
  var typed = $('f-symbol').value.trim();
  api().symbol_search(typed).then(function (r) {
    if (gen !== SD.gen) return; // a later keystroke already asked
    var items = r.symbols || [];
    // The one exact match is already chosen; a dropdown repeating it only blinks.
    if (!items.length || (items.length === 1 && items[0] === typed.toUpperCase())) {
      symbolDropHide();
      return;
    }
    SD.items = items;
    SD.sel = -1;
    var drop = $('symbol-drop');
    drop.textContent = '';
    items.forEach(function (name, i) {
      var b = document.createElement('button');
      b.type = 'button';
      b.setAttribute('role', 'option');
      b.textContent = name;
      b.addEventListener('click', function () { symbolPick(name); });
      drop.appendChild(b);
    });
    drop.hidden = false;
    $('f-symbol').setAttribute('aria-expanded', 'true');
  }, function () { /* the engine will answer the next keystroke */ });
}

function symbolDropHide() {
  SD.sel = -1;
  SD.items = [];
  $('symbol-drop').hidden = true;
  $('f-symbol').setAttribute('aria-expanded', 'false');
}

function symbolPick(name) {
  var input = $('f-symbol');
  input.value = name;
  symbolDropHide();
  input.dispatchEvent(new Event('input')); // the one handler does the rest
  SD.gen++; // and its re-suggest is discarded: a picked name needs no list
  symbolDropHide();
}

function symbolDropKey(ev) {
  if ($('symbol-drop').hidden) return;
  if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
    ev.preventDefault();
    var step = ev.key === 'ArrowDown' ? 1 : -1;
    SD.sel = (SD.sel + step + SD.items.length) % SD.items.length;
    var kids = $('symbol-drop').children;
    for (var i = 0; i < kids.length; i++) kids[i].classList.toggle('sel', i === SD.sel);
    if (kids[SD.sel]) kids[SD.sel].scrollIntoView({ block: 'nearest' });
  } else if (ev.key === 'Enter' && SD.sel >= 0) {
    ev.preventDefault();
    symbolPick(SD.items[SD.sel]);
  } else if (ev.key === 'Escape') {
    symbolDropHide();
  }
}

function wire() {
  $('f-symbol').value = S.symbol;
  if (defaultRr) $('f-rr').value = defaultRr; // last used rr, back as the default
  $('f-symbol').addEventListener('input', function (ev) {
    var up = ev.target.value.toUpperCase();
    if (up !== ev.target.value) {
      var at = ev.target.selectionStart;
      ev.target.value = up;
      ev.target.setSelectionRange(at, at);
    }
    var prev = S.symbol;
    S.symbol = up.trim();
    symbolChanged(prev); // saves prev's plan, restores (or clears) the new symbol's
    try { localStorage.setItem('dt-symbol', S.symbol); } catch (e) { /* fine */ }
    $('chart-title').firstChild.textContent = (S.symbol || '—') + ' ';
    renderTicket();
    poll();
    pollRates();
    symbolSuggest();
  });
  $('f-symbol').addEventListener('focus', symbolSuggest);
  $('f-symbol').addEventListener('blur', function () {
    // After the click on an option lands; mousedown on the drop keeps it from closing early.
    setTimeout(symbolDropHide, 150);
  });
  $('f-symbol').addEventListener('keydown', symbolDropKey);
  $('symbol-drop').addEventListener('mousedown', function (ev) { ev.preventDefault(); });
  $('chart-title').firstChild.textContent = (S.symbol || '—') + ' ';

  $('watch-star').addEventListener('click', function () {
    if (!S.symbol) return;
    var i = S.watch.indexOf(S.symbol);
    if (i >= 0) {
      S.watch.splice(i, 1);
      say(S.symbol + ' is off the watch strip.', '');
    } else if (S.watch.length >= WATCH_CAP) {
      say(WATCH_CAP + ' symbols is the cap — unstar one first.', 'bad');
      return;
    } else {
      S.watch.push(S.symbol);
      say(S.symbol + ' is on the watch strip; its quote stays live.', '');
    }
    saveWatch();
    renderStar();
    renderWatch();
    poll(); // the engine learns the new list now, not on the next scheduled poll
  });
  renderStar();
  renderWatch();

  // Alt+1…Alt+8 jumps the ticket to that chip, counted left to right.
  document.addEventListener('keydown', function (ev) {
    if (!ev.altKey || ev.ctrlKey || ev.metaKey || S.page !== 'trading') return;
    var n = parseInt(ev.key, 10);
    if (!(n >= 1 && n <= S.watch.length)) return;
    ev.preventDefault();
    pickWatch(S.watch[n - 1]);
  });

  ['f-stop', 'f-entry'].forEach(function (id) {
    $(id).addEventListener('input', function () { onLevelTyped(id === 'f-stop' ? 'sl' : 'entry'); });
  });
  $('f-rr').addEventListener('input', function () { onLevelTyped('rr'); });
  $('f-tp').addEventListener('input', function () { onLevelTyped('tp'); });
  $('f-expiry').addEventListener('input', function () { S.notice = ''; renderTicket(); });

  wireDropdown('dd-rr', function (value) {
    $('f-rr').value = value;
    onLevelTyped('rr');
  });
  wireDropdown('dd-expiry', function (value) {
    $('f-expiry').value = value;
    S.notice = '';
    renderTicket();
  });

  $('type-row').addEventListener('click', function (ev) {
    var btn = ev.target.closest('button[data-type]');
    if (!btn) return;
    S.type = btn.dataset.type;
    document.querySelectorAll('#type-row button').forEach(function (b) {
      b.setAttribute('aria-pressed', String(b === btn));
    });
    $('pending-fields').hidden = S.type === 'market';
    S.notice = '';
    seedEntry();
    renderTicket();
  });

  $('tf-row').addEventListener('click', function (ev) {
    var btn = ev.target.closest('button[data-tf]');
    if (!btn) return;
    S.tf = btn.dataset.tf;
    try { localStorage.setItem('dt-tf', S.tf); } catch (e) { /* fine */ }
    document.querySelectorAll('#tf-row button').forEach(function (b) {
      b.setAttribute('aria-pressed', String(b === btn));
    });
    document.querySelector('.chart-tf').textContent = '· ' + S.tf;
    S.candlesKey = '';
    cacheShow(); // last-seen bars for this timeframe draw now; the fresh ones follow
    pollRates();
  });
  document.querySelectorAll('#tf-row button').forEach(function (b) {
    b.setAttribute('aria-pressed', String(b.dataset.tf === S.tf));
  });
  document.querySelector('.chart-tf').textContent = '· ' + S.tf;

  $('place-btn').addEventListener('click', placeOrder);
  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter' && ev.target.tagName === 'INPUT') {
      if (S.mode === 'new' && ev.target.id.indexOf('f-') === 0) placeOrder();
      else if (S.mode === 'modify' && ev.target.id.indexOf('m-') === 0) applyModify();
      else if (ev.target.id === 'st-name' || ev.target.id === 'st-live-word'
               || ev.target.id === 'an-name') {
        var ok = $('modal-confirm');
        if (!ok.hidden && !ok.disabled) ok.click();
      }
      else if (ev.target.id.indexOf('cfg-') === 0 && $('modal-back').hidden) saveSettingsFlow();
      else if (ev.target.id.indexOf('td-') === 0 && $('modal-back').hidden) saveTdetailFlow();
    }
    if (ev.key === 'Escape') {
      closeDropdowns();
      if (!$('modal-back').hidden) { closeModal(); return; }
      if (!$('ctx-menu').hidden) { closeMenu(); return; }
      if (S.page === 'tdetail') { showPage('terminals'); return; }
      if (S.page === 'guards' && G.from) {
        var from = G.from;
        G.from = null;
        openTerminalDetail(from.tid);
        return;
      }
      if (S.mode === 'modify') exitModify();
    }
  });
  document.addEventListener('click', function () {
    closeDropdowns();
    closeMenu();
  });
  wireTips();

  $('reset-btn').addEventListener('click', function () {
    ['f-stop', 'f-rr', 'f-tp', 'f-entry'].forEach(function (id) { $(id).value = ''; });
    if (defaultRr) $('f-rr').value = defaultRr; // reset keeps the remembered rr
    $('f-expiry').value = '';
    S.type = 'market';
    S.lastTouched = 'rr';
    memoForget(S.symbol); // reset is also "forget this symbol's plan"
    document.querySelectorAll('#type-row button').forEach(function (b) {
      b.setAttribute('aria-pressed', String(b.dataset.type === 'market'));
    });
    $('pending-fields').hidden = true;
    say('Ticket reset.', '');
  });

  $('halt-btn').addEventListener('click', function () {
    if (S.haltBusy) return;
    S.haltBusy = true;
    api().toggle_halt().then(function (r) {
      S.haltBusy = false;
      toast(r.message, r.ok ? 'ok' : 'bad');
      poll();
    }, function () { S.haltBusy = false; });
  });

  $('profile-btn').addEventListener('click', profilesFlow);
  $('flatten-btn').addEventListener('click', flattenFlow);
  $('win-min').addEventListener('click', function () { api().win_minimize(); });
  $('win-max').addEventListener('click', function () { api().win_toggle_max(); });
  $('win-close').addEventListener('click', function () { api().win_close(); });

  // The title bar drags the window natively — the system move loop gives edge snapping
  // and restore-from-maximized for free. The native loop swallows the mouseups, so a
  // double click is detected by timing two downs rather than waiting for dblclick.
  var lastDragDown = 0;
  document.querySelectorAll('.drag-region').forEach(function (el) {
    el.addEventListener('mousedown', function (ev) {
      if (ev.button !== 0) return;
      ev.preventDefault();
      var now = Date.now();
      if (now - lastDragDown < 350) {
        lastDragDown = 0;
        api().win_toggle_max();
        return;
      }
      lastDragDown = now;
      api().win_drag();
    });
  });
  document.querySelectorAll('#resize-zones .rz').forEach(function (el) {
    el.addEventListener('mousedown', function (ev) {
      if (ev.button !== 0) return;
      ev.preventDefault();
      api().win_resize(el.dataset.edge);
    });
  });

  $('mod-apply').addEventListener('click', applyModify);
  $('mod-cancel').addEventListener('click', exitModify);
  $('m-be').addEventListener('click', function () {
    if (S.modRow) {
      $('m-sl').value = px(S.modRow.entry);
      $('mod-notice').textContent = '';
      renderModify();
    }
  });
  ['m-entry', 'm-sl', 'm-tp'].forEach(function (id) {
    $(id).addEventListener('input', function () {
      $('mod-notice').textContent = '';
      renderModify();
    });
  });

  document.querySelectorAll('.nav-item.disabled').forEach(function (a) {
    a.addEventListener('click', function (ev) { ev.preventDefault(); });
  });
  document.querySelectorAll('#sidebar .nav-item[data-page]').forEach(function (a) {
    a.addEventListener('click', function (ev) {
      ev.preventDefault();
      if (a.classList.contains('disabled')) return;
      // Arriving at Guards by the sidebar is arriving fresh: the way back to a
      // terminal's page belongs only to the visit its guard line started.
      if (a.dataset.page === 'guards') G.from = null;
      showPage(a.dataset.page);
    });
  });

  // The sidebar folds to an icon rail and back on its chevron; each page keeps its
  // data-tip, so the icons still say their names. Remembered per machine.
  function sideApply(slim) {
    document.body.classList.toggle('side-slim', slim);
    var t = $('side-toggle');
    t.setAttribute('aria-pressed', String(slim));
    t.setAttribute('data-tip', slim ? 'Expand the sidebar' : 'Collapse the sidebar');
    t.setAttribute('aria-label', slim ? 'Expand the sidebar' : 'Collapse the sidebar');
  }
  $('side-toggle').addEventListener('click', function () {
    var slim = !document.body.classList.contains('side-slim');
    sideApply(slim);
    try { localStorage.setItem('dt-side-slim', slim ? '1' : '0'); } catch (e) { /* fine */ }
  });
  try {
    if (localStorage.getItem('dt-side-slim') === '1') sideApply(true);
  } catch (e) { /* the default, open, is fine */ }

  // --- terminals page ---
  $('ctrader-btn').addEventListener('click', ctraderLoginFlow);
  $('hidden-btn').addEventListener('click', function (ev) {
    ev.stopPropagation();
    var menu = $('hidden-menu');
    var opening = menu.hidden;
    closeDropdowns();
    closeMenu();
    menu.hidden = !opening;
    $('hidden-btn').setAttribute('aria-expanded', String(opening));
  });
  // Unhide clicks stay inside the list, which keeps itself open until the last terminal
  // leaves it; a click anywhere else, or Escape, closes it with the other dropdowns.
  $('hidden-menu').addEventListener('click', function (ev) { ev.stopPropagation(); });
  $('rescan-btn').addEventListener('click', function () {
    if (T.rescanning) return;
    T.rescanning = true;
    var btn = $('rescan-btn');
    btn.textContent = 'Rescanning…';
    btn.disabled = true;
    function done() {
      T.rescanning = false;
      btn.textContent = 'Rescan';
      btn.disabled = false;
    }
    api().rescan().then(function (r) {
      done();
      toast(r.message, r.ok ? 'ok' : 'bad');
      T.drawn = '';
      pollTerminals();
    }, function () {
      done();
      toast('The engine did not answer; try again.', 'bad');
    });
  });
  $('modal-confirm').addEventListener('click', function () {
    var fn = modalOnConfirm;
    closeModal();
    if (fn) fn();
  });
  $('modal-alt').addEventListener('click', function () {
    if (modalOnAlt) modalOnAlt(); // a step onward: the modal stays up, the screen swaps
  });
  $('modal-cancel').addEventListener('click', closeModal);
  // Close on a click on the backdrop itself -- but only when the press began there too.
  // Selecting text in a field can end with the pointer over the backdrop, and the click
  // event then lands on it (the common ancestor); that is a selection, not a dismissal.
  var modalPressOnBack = false;
  $('modal-back').addEventListener('pointerdown', function (ev) {
    modalPressOnBack = ev.target === $('modal-back');
  });
  $('modal-back').addEventListener('click', function (ev) {
    if (ev.target === $('modal-back') && modalPressOnBack) closeModal();
  });
  $('ctx-menu').addEventListener('click', function (ev) { ev.stopPropagation(); });

  // --- guards page ---
  function selRule() {
    var live = G.live;
    if (!live) return null;
    return live.rules.filter(function (r) { return r.id === G.selected; })[0] || null;
  }
  var pickBtn = $('guard-pick-btn');
  var pickMenu = $('guard-pick-menu');
  var pickSearch = $('guard-pick-search');
  pickBtn.addEventListener('click', function (ev) {
    ev.stopPropagation();
    var opening = pickMenu.hidden;
    closeDropdowns();
    if (opening) {
      pickSearch.value = '';
      buildGuardPickList();
      pickMenu.hidden = false;
      pickBtn.setAttribute('aria-expanded', 'true');
      pickSearch.focus();
    }
  });
  pickMenu.addEventListener('click', function (ev) { ev.stopPropagation(); });
  pickSearch.addEventListener('input', buildGuardPickList);
  pickSearch.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') {
      var first = $('guard-pick-list').querySelector('.gp-item');
      if (first) first.click();
    }
  });
  $('g-add').addEventListener('click', addRuleFlow);
  $('g-templates').addEventListener('click', templatesFlow);
  $('g-copy').addEventListener('click', copyFromFlow);
  $('g-all').addEventListener('change', function () { gact(api().guard_toggle_all(G.tid)); });
  $('g-change').addEventListener('click', function () {
    var r = selRule();
    if (r) openRuleForm(r.type, r.id);
  });
  $('g-toggle').addEventListener('click', function () {
    var r = selRule();
    if (r) gact(api().guard_toggle_rule(G.tid, r.id));
  });
  $('g-remove').addEventListener('click', function () {
    var r = selRule();
    if (r) removeRuleFlow(r);
  });
  $('g-clear').addEventListener('click', function () {
    var r = selRule();
    if (r) clearLatchFlow(r);
  });

  $('news-mine').addEventListener('change', function () {
    N.mine = $('news-mine').checked;
    try { localStorage.setItem('dt-news-mine', N.mine ? '1' : ''); } catch (e) { /* fine */ }
    renderNews();
  });
  $('news-rescan').addEventListener('click', function () {
    if (N.scanning) return;
    N.scanning = true;
    var b = $('news-rescan');
    b.disabled = true;
    b.textContent = 'Scanning…';
    function back() {
      N.scanning = false;
      b.disabled = false;
      b.textContent = 'Rescan now';
    }
    api().news_rescan().then(function (r) {
      back();
      toast(r.message, r.ok ? 'ok' : 'bad');
      N.drawn = '';
      pollNews();
    }, function () {
      back();
      toast('The engine did not answer; try again.', 'bad');
    });
  });
  // --- history page ---
  $('hist-failed').addEventListener('change', function () {
    H.failed = $('hist-failed').checked;
    histFilterChanged();
  });
  var histFindTimer = null;
  $('hist-find').addEventListener('input', function () {
    clearTimeout(histFindTimer);
    histFindTimer = setTimeout(function () {
      var now = $('hist-find').value.trim();
      if (now === H.find) return;
      H.find = now;
      histFilterChanged();
    }, 250);
  });

  // --- the log dock ---
  $('log-btn').addEventListener('click', function () { setLogOpen(!LG.open); });
  $('log-close').addEventListener('click', function () { setLogOpen(false); });
  var grip = $('logdock-grip');
  grip.addEventListener('pointerdown', function (ev) {
    if (ev.button !== 0) return;
    ev.preventDefault();
    grip.classList.add('held');
    grip.setPointerCapture(ev.pointerId);
    var startY = ev.clientY, startH = $('logdock').offsetHeight;
    function move(e) {
      LG.h = logClampH(startH + (startY - e.clientY));
      $('logdock').style.height = LG.h + 'px';
    }
    function up() {
      grip.classList.remove('held');
      grip.removeEventListener('pointermove', move);
      grip.removeEventListener('pointerup', up);
      grip.removeEventListener('pointercancel', up);
      try { localStorage.setItem('dt-log-h', String(LG.h)); } catch (e2) { /* fine */ }
    }
    grip.addEventListener('pointermove', move);
    grip.addEventListener('pointerup', up);
    grip.addEventListener('pointercancel', up);
  });
  $('log-problems').addEventListener('change', function () {
    LG.problems = $('log-problems').checked;
    try { localStorage.setItem('dt-log-problems', LG.problems ? '1' : ''); } catch (e) { /* fine */ }
    logFilterChanged();
  });
  var logFindTimer = null;
  $('log-find').addEventListener('input', function () {
    clearTimeout(logFindTimer);
    logFindTimer = setTimeout(function () {
      var now = $('log-find').value.trim();
      if (now === LG.find) return;
      LG.find = now;
      logFilterChanged();
    }, 250);
  });

  // --- prop accounts page ---

  // --- rotation page ---
  $('bins-new').addEventListener('click', binsNewFlow);
  $('bins-period').addEventListener('click', binsPeriodFlow);
  $('bins-breakers').addEventListener('click', binsBreakersFlow);
  $('bins-setup').addEventListener('click', binsSetupFlow);
  $('bins-stop').addEventListener('click', binsStopFlow);
  $('bins-recompute').addEventListener('click', function () {
    bact(api().bins_recompute());
  });

  // --- settings page ---
  CFG_INPUTS.forEach(function (id) {
    $(id).addEventListener('input', cfgChanged);
  });
  ['cfg-profile-mode', 'cfg-dry', 'cfg-closing'].forEach(function (id) {
    $(id).addEventListener('click', function (ev) {
      var btn = ev.target.closest('button[data-value]');
      if (!btn) return;
      setSeg(id, btn.dataset.value);
      cfgChanged();
    });
  });
  $('cfg-save').addEventListener('click', function () { saveAllFlow(); });
  $('cat-back').addEventListener('click', function () {
    var r = RET;
    if (!r) return;
    if (r.tid) G.tid = r.tid;
    showPage('guards');
    openRuleForm(r.type, r.ruleId, r);
  });
  ['currencies'].concat(CAT_CLASSES).forEach(function (c) {
    $('cat-' + c).addEventListener('input', function () {
      catShowErrors({});
      catGrow(this);
      cfgChanged(); // the changes line under Save says the catalog rides along
    });
  });
  $('cfg-revert').addEventListener('click', revertSettingsFlow);

  // --- terminal detail page ---
  $('td-back').addEventListener('click', function () { showPage('terminals'); });
  $('td-tab-overview').addEventListener('click', function () { tdShowTab('overview'); });
  $('td-tab-account').addEventListener('click', function () { tdShowTab('account'); });
  $('td-tab-settings').addEventListener('click', function () { tdShowTab('settings'); });

  // --- the Account tab's own controls (the dynamic ones are built per render) ---
  $('ah-name-save').addEventListener('click', function () {
    if (!AH.live || !AH.live.key) return;
    aact(api().rename_account(D.tid, $('ah-name').value));
  });
  $('ah-isprop').addEventListener('change', hubPropToggle);
  $('ah-facts-save').addEventListener('click', hubFactsSave);
  $('ah-cont').addEventListener('click', hubContPick);
  $('ah-cont-clear').addEventListener('click', function () {
    AHF.cont = null;
    AHF.contPicked = false;
    AH.drawn = '';
    renderAccountHub();
  });
  $('ah-forget').addEventListener('click', hubForgetFlow);
  $('ah-company').addEventListener('input', function () {
    AHF.companyDirty = true;
    companySuggest();
  });
  $('ah-company').addEventListener('focus', companySuggest);
  $('ah-company').addEventListener('blur', function () {
    // Late enough that a click on a suggestion lands first — the symbol field's way.
    setTimeout(companyDropHide, 150);
  });
  $('ah-company').addEventListener('keydown', companyDropKey);
  $('ah-fee').addEventListener('input', function () { AHF.feeDirty = true; });
  $('ah-g-all').addEventListener('change', function () {
    aact(api().guard_toggle_all(D.tid));
  });
  $('ah-g-initial').addEventListener('change', function () {
    var g = AH.live ? AH.live.guards : null;
    if (!g) return;
    var had = g.initialBalance === null || g.initialBalance === undefined
      ? '' : String(g.initialBalance);
    var now = $('ah-g-initial').value.trim();
    if (now !== had) aact(api().guard_set_initial(D.tid, now));
  });
  $('ah-g-add').addEventListener('click', function () { addRuleFlow(); });
  $('ah-g-templates').addEventListener('click', function () { templatesFlow(); });
  $('ah-g-copy').addEventListener('click', function () { copyFromFlow(); });
  $('ov-rule-edit').addEventListener('click', function () { tdShowTab('settings'); });
  $('td-login-btn').addEventListener('click', function () {
    if (D.tid) accountLoginFlow({ tid: D.tid });
  });
  TD_INPUTS.forEach(function (n) {
    $('td-f-' + n).addEventListener('input', function () {
      if (TD_SLIDERS.indexOf(n) >= 0) tdSlider('td-', n);
      tdChanged();
    });
  });
  TD_M_INPUTS.forEach(function (n) {
    $('td-m-' + n).addEventListener('input', function () {
      if (TD_M_SLIDERS.indexOf(n) >= 0) tdSlider('td-m-', n);
      tdChanged();
    });
  });
  TD_SLIDERS.forEach(function (n) {
    $('td-sl-' + n).addEventListener('input', function () {
      $('td-f-' + n).value = $('td-sl-' + n).value;
      tdChanged();
    });
  });
  TD_M_SLIDERS.forEach(function (n) {
    $('td-m-sl-' + n).addEventListener('input', function () {
      $('td-m-' + n).value = $('td-m-sl-' + n).value;
      tdChanged();
    });
  });
  TD_TICKS.forEach(function (n) {
    $('td-f-' + n).addEventListener('change', tdChanged);
  });
  ['td-f-sizing_mode', 'td-f-no_stop_policy', 'td-f-breakeven_mode', 'td-f-invert',
    'td-m-management', 'td-m-breakeven_mode'].forEach(function (id) {
    $(id).addEventListener('click', function (ev) {
      var btn = ev.target.closest('button[data-value]');
      if (!btn) return;
      setSeg(id, btn.dataset.value);
      tdChanged();
    });
  });
  $('td-save').addEventListener('click', saveTdetailFlow);
  $('td-revert').addEventListener('click', revertTdetailFlow);
  $('td-m-save').addEventListener('click', saveTdetailFlow);
  $('td-m-revert').addEventListener('click', revertTdetailFlow);
  $('td-guard-link').addEventListener('click', function () {
    if (!D.tid) return;
    G.tid = D.tid;
    G.from = { tid: D.tid, name: D.live ? D.live.name : '', tab: D.tab };
    G.drawn = '';
    showPage('guards');
  });
  $('guard-back').addEventListener('click', function () {
    var from = G.from;
    G.from = null;
    if (from) openTerminalDetail(from.tid, from.tab);
  });
  $('td-live-btn').addEventListener('click', function () {
    var live = D.live;
    if (!live || !live.card) return;
    liveOverrideFlow({ tid: D.tid, name: live.name }, !live.card.allowLive);
  });
  var cfBtn = document.querySelector('#td-copyfrom .dd-btn');
  var cfMenu = $('td-copyfrom-menu');
  cfBtn.addEventListener('click', function (ev) {
    ev.stopPropagation();
    var opening = cfMenu.hidden;
    closeDropdowns();
    if (!opening) return;
    cfMenu.textContent = '';
    ((D.live && D.live.copyFrom) || []).forEach(function (src) {
      var opt = document.createElement('button');
      opt.type = 'button';
      opt.setAttribute('role', 'option');
      opt.textContent = src.name;
      opt.addEventListener('click', function (e) {
        e.stopPropagation();
        cfMenu.hidden = true;
        tdCopyFromPicked(src);
      });
      cfMenu.appendChild(opt);
    });
    cfMenu.hidden = false;
  });

  function commitInitial() {
    var live = G.live;
    if (!live || !live.hasAccount) return;
    var now = $('g-initial').value.trim();
    var had = live.initialBalance === null || live.initialBalance === undefined
      ? '' : String(live.initialBalance);
    if (now !== had) gact(api().guard_set_initial(G.tid, now));
  }
  $('g-initial').addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') { ev.target.blur(); }
  });
  $('g-initial').addEventListener('blur', commitInitial);
}

// The build's own words about itself: every release's notes, newest first, in the one
// modal. Opened from the version label on the status bar, the Help page's link — and once
// by itself on the first launch of a new version, where any way of dismissing it marks the
// notes read, so it never nags. VER is filled once at start; the build cannot change under
// a running window.
var VER = { notes: [], unseen: false };

function whatsNewFlow() {
  var body = document.createElement('div');
  VER.notes.forEach(function (n) {
    var head = document.createElement('div');
    head.className = 'notes-ver';
    head.textContent = 'v' + n.version;
    var when = document.createElement('span');
    when.className = 'muted';
    when.textContent = ' · ' + n.date;
    head.appendChild(when);
    body.appendChild(head);
    var ul = document.createElement('ul');
    ul.className = 'notes-lines';
    n.lines.forEach(function (line) {
      var li = document.createElement('li');
      li.textContent = line;
      ul.appendChild(li);
    });
    body.appendChild(ul);
  });
  showModal({
    title: 'What’s new',
    body: body,
    cancel: 'Close',
    onClose: function () {
      if (!VER.unseen) return;
      VER.unseen = false;
      $('ver-dot').hidden = true;
      api().notes_seen().catch(function () {});
    }
  });
}

function start() {
  // Once, not polled: the build cannot change under a running window. A source run says
  // so, because it works against the dev data root, not the installed app's.
  api().version_state().then((v) => {
    if (!v || !v.version) return;
    const el = document.getElementById('help-sub');
    if (el) el.append(` · v${v.version}${v.dev ? ' · running from source (dev data)' : ''}`);
    VER.notes = v.notes || [];
    VER.unseen = !!v.unseen;
    $('ver-num').textContent = 'v' + v.version;
    $('ver-dot').hidden = !VER.unseen;
    $('ver-btn').hidden = false;
    if (VER.unseen) whatsNewFlow();
  }).catch(() => {});
  $('ver-btn').addEventListener('click', whatsNewFlow);
  $('help-notes').addEventListener('click', whatsNewFlow);
  makeChart();
  wire();
  showPage(S.page);
  poll();
  pollRates();
  setInterval(poll, 600);
  setInterval(pollRates, 1500);
  POLLS.forEach(function (p) { setInterval(p.poll, p.every); });
  // The log dock sits under every page, so its poll follows being open, not the page;
  // two seconds is the TUI log page's own pace.
  if (LG.open) setLogOpen(true);
  setInterval(pollLog, 2000);
}

if (window.pywebview) start();
else window.addEventListener('pywebviewready', start);
