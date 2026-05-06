// Map page: Leaflet + click-to-evaluate + side panel.

(function () {
  function init() {
    if (typeof L === 'undefined') return setTimeout(init, 80);

    const params = new URLSearchParams(window.location.search);
    const urlLat = parseFloat(params.get('lat'));
    const urlLon = parseFloat(params.get('lon'));
    const hasUrlCoord = Number.isFinite(urlLat) && Number.isFinite(urlLon);
    const startLat = hasUrlCoord ? urlLat : 43.5237;   // Decker, MI
    const startLon = hasUrlCoord ? urlLon : -83.0644;
    const startCrop = params.get('crop') || 'corn';
    if (startCrop === 'soybeans') document.getElementById('mCropSoy').checked = true;

    const map = L.map('map').setView([startLat, startLon], hasUrlCoord ? 11 : 9);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      attribution: '&copy; OpenStreetMap contributors',
    }).addTo(map);

    if (hasUrlCoord) addPin(startLat, startLon, startCrop);

    const pins = [];
    const panel = document.getElementById('mapPanel');
    const emptyPanelHTML = `<p class="muted">Click anywhere on the map to evaluate that point. Drop pins on specific fields to compare.</p>`;
    const clearBtn = document.getElementById('clearPinsBtn');
    clearBtn.addEventListener('click', clearAllPins);

    const PIN_COOLDOWN_MS = 1000;
    let pinInFlight = false;
    let lastVerdictAt = 0;
    map.on('click', (e) => {
      if (pinInFlight) return;
      const remaining = PIN_COOLDOWN_MS - (Date.now() - lastVerdictAt);
      if (remaining > 0) return;
      const crop = document.querySelector('input[name="mcrop"]:checked').value;
      addPin(e.latlng.lat, e.latlng.lng, crop);
    });

    document.getElementById('mapSearch').addEventListener('submit', async (e) => {
      e.preventDefault();
      const q = document.getElementById('mapZip').value.trim();
      if (!q) return;
      const crop = document.querySelector('input[name="mcrop"]:checked').value;
      panel.innerHTML = `<p class="muted">Searching for "${escapeHTML(q)}"…</p>`;
      try {
        const r = await fetch(`/api/evaluate?zip=${encodeURIComponent(q)}&crop=${crop}`);
        if (!r.ok) {
          const body = await r.json().catch(() => ({}));
          throw new Error(body.detail || `Search failed (${r.status})`);
        }
        const data = await r.json();
        map.setView([data.location.lat, data.location.lon], 11);
        renderPanel(data);
        const pin = L.marker([data.location.lat, data.location.lon]).addTo(map);
        bindPinPopup(pin, data);
        pin.openPopup();
        pins.push({ pin, data });
        updateClearBtn();
        loadPestPressure(data.location.lat, data.location.lon);
      } catch (err) {
        panel.innerHTML = `<p class="error">${escapeHTML(err.message)}</p>`;
      }
    });

    async function addPin(lat, lon, crop) {
      pinInFlight = true;
      const tmpMarker = L.marker([lat, lon], { opacity: 0.7 }).addTo(map);
      tmpMarker.bindPopup(`<em>Evaluating ${lat.toFixed(3)}, ${lon.toFixed(3)}…</em>`, { closeButton: false });
      tmpMarker.openPopup();
      panel.innerHTML = `<p class="muted">Evaluating ${lat.toFixed(3)}, ${lon.toFixed(3)}…</p>`;
      try {
        const r = await fetch(`/api/evaluate?lat=${lat}&lon=${lon}&crop=${crop}`);
        if (!r.ok) {
          const body = await r.json().catch(() => ({}));
          throw new Error(body.detail || `Eval failed (${r.status})`);
        }
        const data = await r.json();
        tmpMarker.setOpacity(1);
        tmpMarker.unbindPopup();
        bindPinPopup(tmpMarker, data);
        tmpMarker.openPopup();
        renderPanel(data);
        pins.push({ pin: tmpMarker, data });
        renderPinList();
        updateClearBtn();
        loadPestPressure(data.location.lat, data.location.lon);
      } catch (err) {
        map.removeLayer(tmpMarker);
        panel.innerHTML = `<p class="error">${escapeHTML(err.message)}</p>`;
      } finally {
        lastVerdictAt = Date.now();
        pinInFlight = false;
      }
    }

    function renderPanel(data) {
      const order = { low: 0, moderate: 1, high: 2 };
      const level = data.risks.reduce((acc, r) => order[r.level] > order[acc] ? r.level : acc, 'low');
      const params = new URLSearchParams({ lat: data.location.lat, lon: data.location.lon, crop: data.crop.key });
      const survivalPct = data.survival && data.survival.point_pct != null ? data.survival.point_pct : null;
      const survivalText = survivalPct != null ? `${survivalPct}% survival today` : escapeHTML(data.recommendation);
      panel.innerHTML = `
        <h3>${escapeHTML(data.location.place)}</h3>
        <p class="muted">${escapeHTML(data.crop.label)}</p>
        <p class="mini-verdict" data-level="${level}">${survivalText}</p>
        <p>${escapeHTML(data.verdict_detail)}</p>
        <ul class="risk-list">
          ${data.risks.map(r => `
            <li class="risk-card" data-level="${r.level}">
              <span class="risk-icon">${r.level === 'high' ? '!' : r.level === 'moderate' ? '~' : '✓'}</span>
              <div class="risk-body">
                <h3>${escapeHTML(r.name)}</h3>
                <p class="headline">${escapeHTML(r.headline)}</p>
              </div>
              <span class="risk-metric">${escapeHTML(r.metric || '')}</span>
            </li>`).join('')}
        </ul>
        <div style="margin-top:12px; display:flex; gap:8px;">
          <a class="btn primary small" href="/results?${params}">Full report</a>
          <button class="btn ghost small" id="savePin" type="button">Save</button>
        </div>
        <div id="pinListWrap"></div>
      `;
      document.getElementById('savePin').addEventListener('click', () => {
        window.PlantSafe.saveField({
          lat: data.location.lat, lon: data.location.lon,
          place: data.location.place, crop: data.crop.key,
        });
        document.getElementById('savePin').textContent = 'Saved ✓';
      });
      renderPinList();
    }

    function renderPinList() {
      const wrap = document.getElementById('pinListWrap');
      if (!wrap || pins.length < 2) return;
      const order = { low: 0, moderate: 1, high: 2 };
      const items = pins.slice().reverse().map((p, i) => {
        const level = p.data.risks.reduce((acc, r) => order[r.level] > order[acc] ? r.level : acc, 'low');
        const pct = p.data.survival && p.data.survival.point_pct != null ? p.data.survival.point_pct : null;
        const label = pct != null ? `${pct}%` : escapeHTML(p.data.recommendation);
        return `<li>
          <span>${escapeHTML(p.data.location.place)}</span>
          <strong style="color:var(--${level === 'low' ? 'good' : level === 'moderate' ? 'warn' : 'bad'})">${label}</strong>
        </li>`;
      }).join('');
      wrap.innerHTML = `<ul class="pin-list">${items}</ul>`;
    }

    function popupHTML(data) {
      const order = { low: 0, moderate: 1, high: 2 };
      const level = data.risks.reduce((acc, r) => order[r.level] > order[acc] ? r.level : acc, 'low');
      const color = level === 'low' ? '#2e7d4f' : level === 'moderate' ? '#c89028' : '#b03a2e';
      const pct = data.survival && data.survival.point_pct != null ? data.survival.point_pct : null;
      const headline = pct != null ? `${pct}% survival today` : escapeHTML(data.recommendation);
      return `<button class="pin-popup-close" data-pin-delete title="Remove pin" aria-label="Remove pin">×</button>
              <strong>${escapeHTML(data.location.place)}</strong><br>
              <span style="color:${color};font-weight:700">${headline}</span><br>
              ${escapeHTML(data.crop.label)}`;
    }

    function bindPinPopup(pin, data) {
      pin.bindPopup(popupHTML(data), { closeButton: false });
      pin.on('popupopen', (e) => {
        const btn = e.popup.getElement().querySelector('[data-pin-delete]');
        if (btn) btn.onclick = () => removePin(pin);
      });
    }

    function removePin(pin) {
      pin.closePopup();
      map.removeLayer(pin);
      const idx = pins.findIndex(p => p.pin === pin);
      if (idx >= 0) pins.splice(idx, 1);
      if (pins.length === 0) panel.innerHTML = emptyPanelHTML;
      else renderPinList();
      updateClearBtn();
    }

    function clearAllPins() {
      pins.forEach(p => map.removeLayer(p.pin));
      pins.length = 0;
      panel.innerHTML = emptyPanelHTML;
      updateClearBtn();
    }

    function updateClearBtn() {
      clearBtn.hidden = pins.length === 0;
    }

    function loadPestPressure(lat, lon) {
      const pestEl = document.getElementById('pestInfo');
      if (!pestEl) return;
      pestEl.innerHTML = '<p class="muted small">Loading pest data…</p>';
      fetch(`/api/pest-pressure?lat=${lat}&lon=${lon}`)
        .then(r => r.ok ? r.json() : Promise.reject())
        .then(data => {
          const pests = data.pests || {};
          const keys = Object.keys(pests);
          if (!keys.length) {
            pestEl.innerHTML = '<p class="muted small">No pest data available for this location.</p>';
            return;
          }
          pestEl.innerHTML = keys.map(k => {
            const p = pests[k];
            const color = p.tier === 'high' ? 'var(--bad)' : p.tier === 'moderate' ? 'var(--warn)' : 'var(--good)';
            return `<div class="pest-row">
              <span class="pest-dot" style="background:${color}"></span>
              <span class="pest-name">${escapeHTML(p.label)}</span>
              <span class="pest-tier" style="color:${color}">${p.tier}</span>
            </div>`;
          }).join('') + `<p class="muted small" style="margin-top:8px">Source: Extension survey aggregates &amp; ISU ICM trap network</p>`;
        })
        .catch(() => {
          pestEl.innerHTML = '<p class="muted small">Could not load pest data.</p>';
        });
    }

    function escapeHTML(s) { return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
  }

  init();
})();
