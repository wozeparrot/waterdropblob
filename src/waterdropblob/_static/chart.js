(() => {
  'use strict';

  const NS = 'http://www.w3.org/2000/svg';
  const palette = ['#fa8970', '#8ed1fe', '#6fc075', '#c59bdf', '#efd27f', '#f1778e', '#ffc5d5', '#73aaf9'];
  let nextId = 0;

  function format(value) {
    if (value === null || value === undefined || value === '' || !Number.isFinite(Number(value))) return '—';
    const number = Number(value);
    if (Object.is(number, -0)) return '0';
    const absolute = Math.abs(number);
    if (absolute !== 0 && (absolute >= 1e6 || absolute < 1e-3)) return number.toExponential(3).replace(/\.0+(?=e)/, '').replace(/(\.\d*?[1-9])0+(?=e)/, '$1');
    if (absolute >= 1000) return number.toLocaleString(undefined, { maximumFractionDigits: 1 });
    if (absolute >= 100) return number.toFixed(1).replace(/\.0$/, '');
    if (absolute >= 1) return number.toFixed(3).replace(/\.0+$/, '').replace(/(\.\d*?[1-9])0+$/, '$1');
    return number.toPrecision(4).replace(/\.0+$/, '').replace(/(\.\d*?[1-9])0+$/, '$1');
  }

  function node(name, attributes = {}, text = null) {
    const element = document.createElementNS(NS, name);
    for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, String(value));
    if (text !== null) element.textContent = String(text);
    return element;
  }

  function niceNumber(range, round) {
    if (!Number.isFinite(range) || range <= 0) return 1;
    const exponent = Math.floor(Math.log10(range));
    const fraction = range / (10 ** exponent);
    let nice;
    if (round) nice = fraction <= 1 ? 1 : fraction <= 2 ? 2 : fraction <= 5 ? 5 : 10;
    else nice = fraction < 1.5 ? 1 : fraction < 3 ? 2 : fraction < 7 ? 5 : 10;
    return nice * (10 ** exponent);
  }

  function scaleDomain(minimum, maximum) {
    if (minimum === maximum) {
      const padding = minimum === 0 ? 1 : Math.max(Math.abs(minimum) * 0.15, 1e-9);
      minimum -= padding;
      maximum += padding;
    }
    const step = niceNumber((maximum - minimum) / 4, true);
    const low = Math.floor(minimum / step) * step;
    const high = Math.ceil(maximum / step) * step;
    const values = [];
    const count = Math.min(12, Math.round((high - low) / step));
    for (let index = 0; index <= count; index += 1) values.push(low + index * step);
    return { low, high, values };
  }

  function cleanSeries(series) {
    return (Array.isArray(series) ? series : []).map((entry, index) => ({
      id: String(entry.id ?? index),
      label: String(entry.label ?? `series ${index + 1}`),
      color: entry.color || palette[index % palette.length],
      points: (Array.isArray(entry.points) ? entry.points : [])
        .map(point => ({ step: Number(point.step), value: Number(point.value), logged_at: point.logged_at }))
        .filter(point => Number.isFinite(point.step) && Number.isFinite(point.value))
        .sort((a, b) => a.step - b.step),
    })).filter(entry => entry.points.length);
  }

  function nearest(points, target) {
    let low = 0;
    let high = points.length - 1;
    while (low < high) {
      const middle = Math.floor((low + high) / 2);
      if (points[middle].step < target) low = middle + 1;
      else high = middle;
    }
    if (low > 0 && Math.abs(points[low - 1].step - target) < Math.abs(points[low].step - target)) return points[low - 1];
    return points[low];
  }

  function empty(container, message) {
    const element = document.createElement('div');
    element.className = 'chart-empty';
    element.textContent = message;
    container.replaceChildren(element);
  }

  function draw(container) {
    const state = container._wdbChart;
    if (!state) return;
    const series = cleanSeries(state.series);
    if (!series.length) {
      empty(container, 'No samples for this metric.');
      return;
    }
    const comparison = container.classList.contains('comparison-chart');
    const width = Math.max(280, Math.round(container.clientWidth || state.options.width || 640));
    const height = state.options.height || Math.max(180, Math.round(container.clientHeight || (comparison ? 390 : 245)));
    if (state.lastWidth === width && state.lastHeight === height && !state.force) return;
    state.lastWidth = width;
    state.lastHeight = height;
    state.force = false;

    const margin = { top: 15, right: 18, bottom: 35, left: width < 420 ? 54 : 65 };
    const innerWidth = Math.max(1, width - margin.left - margin.right);
    const innerHeight = Math.max(1, height - margin.top - margin.bottom);
    const allPoints = series.flatMap(entry => entry.points);
    let xMin = Math.min(...allPoints.map(point => point.step));
    let xMax = Math.max(...allPoints.map(point => point.step));
    if (state.zoom) {
      xMin = state.zoom.min;
      xMax = state.zoom.max;
    } else if (xMin === xMax) {
      const padding = xMin === 0 ? 0.5 : Math.max(Math.abs(xMin) * 0.02, 0.5);
      xMin -= padding;
      xMax += padding;
    }
    const zoomedPoints = state.zoom ? allPoints.filter(point => point.step >= xMin && point.step <= xMax) : allPoints;
    const yPoints = zoomedPoints.length ? zoomedPoints : allPoints;
    const yMin = Math.min(...yPoints.map(point => point.value));
    const yMax = Math.max(...yPoints.map(point => point.value));
    const domain = scaleDomain(yMin, yMax);
    const x = value => margin.left + ((value - xMin) / (xMax - xMin)) * innerWidth;
    const y = value => margin.top + ((domain.high - value) / (domain.high - domain.low)) * innerHeight;

    const svg = node('svg', {
      viewBox: `0 0 ${width} ${height}`,
      role: 'img',
      'aria-label': state.options.label || `Line chart with ${series.length} series`,
      preserveAspectRatio: 'none',
    });
    svg.appendChild(node('title', {}, state.options.label || series.map(entry => `${entry.label}: ${entry.points.length} points`).join(', ')));
    const defs = node('defs');
    const clipId = `wdb-clip-${nextId += 1}`;
    const clip = node('clipPath', { id: clipId });
    clip.appendChild(node('rect', { x: margin.left, y: margin.top, width: innerWidth, height: innerHeight }));
    defs.appendChild(clip);
    svg.appendChild(defs);

    for (const tick of domain.values) {
      const py = y(tick);
      const axisValue = Math.abs(tick) < (domain.high - domain.low) * 1e-10 ? 0 : tick;
      svg.appendChild(node('line', { x1: margin.left, x2: width - margin.right, y1: py, y2: py, class: axisValue === 0 ? 'chart-zero' : 'chart-grid' }));
      svg.appendChild(node('text', { x: margin.left - 8, y: py + 3, 'text-anchor': 'end', class: 'chart-axis' }, format(axisValue)));
    }
    const xTickCount = Math.min(6, Math.max(2, Math.floor(innerWidth / 100)));
    const integerSteps = allPoints.every(point => Number.isInteger(point.step));
    for (let index = 0; index < xTickCount; index += 1) {
      const tick = xMin + ((xMax - xMin) * index) / (xTickCount - 1);
      const px = x(tick);
      const label = integerSteps && xMax - xMin >= 2 ? format(Math.round(tick)) : format(tick);
      svg.appendChild(node('line', { x1: px, x2: px, y1: margin.top, y2: height - margin.bottom, class: 'chart-grid' }));
      svg.appendChild(node('text', { x: px, y: height - 12, 'text-anchor': index === 0 ? 'start' : index === xTickCount - 1 ? 'end' : 'middle', class: 'chart-axis' }, label));
    }

    const lines = node('g', { 'clip-path': `url(#${clipId})` });
    for (const entry of series) {
      const path = entry.points.map((point, index) => `${index ? 'L' : 'M'}${x(point.step).toFixed(2)},${y(point.value).toFixed(2)}`).join(' ');
      if (entry.points.length > 1) lines.appendChild(node('path', { d: path, class: 'chart-line', stroke: entry.color }));
      const last = entry.points[entry.points.length - 1];
      lines.appendChild(node('circle', { cx: x(last.step), cy: y(last.value), r: entry.points.length === 1 ? 3.2 : 2.2, fill: entry.color, class: 'chart-point' }));
    }
    svg.appendChild(lines);

    const crosshair = node('line', { y1: margin.top, y2: height - margin.bottom, class: 'chart-crosshair', visibility: 'hidden' });
    svg.appendChild(crosshair);
    const focus = node('g', { visibility: 'hidden', 'pointer-events': 'none' });
    const focusCircles = series.map(entry => {
      const circle = node('circle', { r: 3.5, fill: entry.color, class: 'chart-point' });
      focus.appendChild(circle);
      return circle;
    });
    svg.appendChild(focus);
    const tooltip = document.createElement('div');
    tooltip.className = 'chart-tooltip';
    tooltip.hidden = true;

    function hideTooltip() {
      tooltip.hidden = true;
      crosshair.setAttribute('visibility', 'hidden');
      focus.setAttribute('visibility', 'hidden');
    }

    const selection = node('rect', { y: margin.top, height: innerHeight, class: 'chart-selection', visibility: 'hidden' });
    svg.appendChild(selection);
    const overlay = node('rect', { x: margin.left, y: margin.top, width: innerWidth, height: innerHeight, fill: 'transparent', style: 'cursor:crosshair;touch-action:pan-y' });
    let dragStart = null;

    function svgX(event) {
      const rect = svg.getBoundingClientRect();
      const raw = ((event.clientX - rect.left) / rect.width) * width;
      return Math.max(margin.left, Math.min(width - margin.right, raw));
    }

    function targetAt(px) {
      return xMin + ((px - margin.left) / innerWidth) * (xMax - xMin);
    }

    overlay.addEventListener('pointerdown', event => {
      if (event.button !== 0) return;
      event.preventDefault();
      hideTooltip();
      dragStart = svgX(event);
      selection.setAttribute('x', dragStart);
      selection.setAttribute('width', 0);
      selection.setAttribute('visibility', 'visible');
      try { overlay.setPointerCapture(event.pointerId); } catch { /* Pointer capture is optional. */ }
    });

    overlay.addEventListener('pointermove', event => {
      const px = svgX(event);
      if (dragStart !== null) {
        selection.setAttribute('x', Math.min(dragStart, px));
        selection.setAttribute('width', Math.abs(px - dragStart));
        return;
      }
      const target = targetAt(px);
      const hovered = series.map(entry => ({ entry, point: nearest(entry.points, target) }));
      const anchor = hovered.reduce((best, current) => Math.abs(current.point.step - target) < Math.abs(best.point.step - target) ? current : best, hovered[0]);
      const anchorX = x(anchor.point.step);
      crosshair.setAttribute('x1', anchorX);
      crosshair.setAttribute('x2', anchorX);
      crosshair.setAttribute('visibility', 'visible');
      focus.setAttribute('visibility', 'visible');
      hovered.forEach(({ point }, index) => {
        focusCircles[index].setAttribute('cx', x(point.step));
        focusCircles[index].setAttribute('cy', y(point.value));
      });
      tooltip.replaceChildren();
      const heading = document.createElement('strong');
      heading.textContent = `step ${format(anchor.point.step)}`;
      tooltip.appendChild(heading);
      for (const { entry, point } of hovered.slice(0, 12)) {
        const line = document.createElement('span');
        line.style.color = entry.color;
        line.textContent = `${entry.label}: ${format(point.value)}`;
        tooltip.appendChild(line);
      }
      if (hovered.length > 12) {
        const remainder = document.createElement('span');
        remainder.textContent = `+ ${hovered.length - 12} more series`;
        tooltip.appendChild(remainder);
      }
      tooltip.hidden = false;
      const containerRect = container.getBoundingClientRect();
      const localX = event.clientX - containerRect.left;
      const localY = event.clientY - containerRect.top;
      const tooltipWidth = tooltip.offsetWidth || 190;
      tooltip.style.left = `${Math.max(4, Math.min(containerRect.width - tooltipWidth - 4, localX + 12))}px`;
      tooltip.style.top = `${Math.max(4, localY - 18)}px`;
    });

    function finishDrag(event, cancelled = false) {
      if (dragStart === null) return;
      const start = dragStart;
      const end = svgX(event);
      dragStart = null;
      selection.setAttribute('visibility', 'hidden');
      try {
        if (overlay.hasPointerCapture(event.pointerId)) overlay.releasePointerCapture(event.pointerId);
      } catch { /* The pointer may already have been released. */ }
      if (!cancelled && Math.abs(end - start) >= 6) {
        const first = targetAt(start);
        const second = targetAt(end);
        state.zoom = { min: Math.min(first, second), max: Math.max(first, second) };
        state.force = true;
        draw(container);
        notifyZoom(state);
      }
    }

    overlay.addEventListener('pointerup', event => finishDrag(event));
    overlay.addEventListener('pointercancel', event => finishDrag(event, true));
    overlay.addEventListener('pointerleave', () => { if (dragStart === null) hideTooltip(); });
    overlay.addEventListener('dblclick', event => {
      event.preventDefault();
      resetZoom(container);
    });
    svg.appendChild(overlay);

    const resetButton = document.createElement('button');
    resetButton.type = 'button';
    resetButton.className = 'chart-reset';
    resetButton.textContent = 'Reset zoom';
    resetButton.hidden = !state.zoom;
    resetButton.addEventListener('click', () => resetZoom(container));
    container.classList.toggle('is-zoomed', Boolean(state.zoom));
    container.replaceChildren(svg, tooltip, resetButton);
  }

  function render(container, series, options = {}) {
    if (!container) return;
    if (container._wdbResizeObserver) {
      container._wdbResizeObserver.disconnect();
      container._wdbResizeObserver = null;
    }
    const zoom = Object.prototype.hasOwnProperty.call(options, 'zoom') ? options.zoom : (container._wdbChart?.zoom || null);
    container._wdbChart = { series, options, zoom, force: true, lastWidth: 0, lastHeight: 0 };
    draw(container);
    if (typeof ResizeObserver !== 'undefined') {
      let frame = 0;
      const observer = new ResizeObserver(() => {
        cancelAnimationFrame(frame);
        frame = requestAnimationFrame(() => {
          const state = container._wdbChart;
          if (state && (Math.round(container.clientWidth) !== state.lastWidth || Math.round(container.clientHeight) !== state.lastHeight)) draw(container);
        });
      });
      observer.observe(container);
      container._wdbResizeObserver = observer;
    }
  }

  function notifyZoom(state) {
    if (typeof state.options.onZoom === 'function') {
      state.options.onZoom(state.zoom ? { min: state.zoom.min, max: state.zoom.max } : null);
    }
  }

  function resetZoom(container) {
    const state = container?._wdbChart;
    if (!state?.zoom) return;
    state.zoom = null;
    state.force = true;
    draw(container);
    notifyZoom(state);
  }

  window.WDBCharts = { render, resetZoom, format, palette };
})();
