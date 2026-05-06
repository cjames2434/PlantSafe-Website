// Results page: fetch /api/evaluate, render verdict + risks + chart + daily strip.

(function () {
  const params = new URLSearchParams(window.location.search);
  const zip  = params.get('zip');
  const lat  = params.get('lat');
  const lon  = params.get('lon');
  let crop = params.get('crop') || 'corn';

  const loading = document.getElementById('loading');
  const errBox = document.getElementById('errorBox');
  const errMsg = document.getElementById('errorMsg');
  const report = document.getElementById('report');
  const cropToggle = document.getElementById('cropToggle');

  const apiQs = new URLSearchParams({ crop });
  if (lat && lon) { apiQs.set('lat', lat); apiQs.set('lon', lon); }
  else if (zip)   { apiQs.set('zip', zip); }
  else { return showError('Missing zip or coordinates in URL.'); }
  syncCropToggle();
  ['tillage', 'residue', 'manure_recent', 'previous_grass', 'herbicide',
   'seed_brand', 'seed_cultivar'].forEach((k) => {
    const v = params.get(k);
    if (v) apiQs.set(k, v);
  });

  let chartInstance = null;
  let latest = null;  // most recent /api/evaluate response
  let navObserver = null;
  load();

  function load() {
    errBox.hidden = true;
    report.hidden = true;
    loading.hidden = false;
    // Cache-bust so the browser doesn't serve a stale Open-Meteo response.
    fetch(`/api/evaluate?${apiQs}&_=${Date.now()}`)
      .then(async (r) => {
        if (!r.ok) {
          const body = await r.json().catch(() => ({}));
          throw new Error(body.detail || body.error || `Request failed (${r.status})`);
        }
        return r.json();
      })
      .then(render)
      .catch((e) => showError(e.message));
  }

  function showError(msg) {
    loading.hidden = true;
    errMsg.textContent = msg;
    errBox.hidden = false;
  }

  function formatUpdatedAt(d) {
    return d.toLocaleString(undefined, {
      weekday: 'short', month: 'short', day: 'numeric',
      hour: 'numeric', minute: '2-digit',
    });
  }

  function worstLevel(risks) {
    const order = { low: 0, moderate: 1, high: 2 };
    return risks.reduce((acc, r) => order[r.level] > order[acc] ? r.level : acc, 'low');
  }

  // Open-Meteo daily times are date-only ("YYYY-MM-DD"). new Date() parses those as
  // UTC midnight, which shifts back a day in any negative-UTC timezone — pin to local.
  function parseLocalDate(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
    if (!m) return new Date(iso);
    return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  }

  function render(data) {
    latest = data;
    loading.hidden = true;
    report.hidden = false;

    document.getElementById('placeName').textContent = data.location.place;
    syncCropToggle();

    const verdict = document.getElementById('verdict');
    const level = worstLevel(data.risks);
    verdict.dataset.level = level;
    document.getElementById('verdictText').textContent = data.recommendation;
    document.getElementById('verdictDetail').textContent = data.verdict_detail;

    renderVerdictConfidence(data);

    document.getElementById('kpiSoil').textContent = `${data.summary.min_soil_temp_f.toFixed(1)}°F`;
    document.getElementById('kpiPrecip').textContent = `${data.summary.total_precip_in_48h.toFixed(2)}"`;
    document.getElementById('kpiUv').textContent = data.summary.max_uv_48h.toFixed(1);

    document.getElementById('mapLink').href =
      `/map?lat=${data.location.lat}&lon=${data.location.lon}&crop=${data.crop.key}`;

    const risks = ensureMaggotFromScm(data.risks || [], data.scm_forecast);
    document.getElementById('riskList').innerHTML = risks.map(riskCard).join('');
    wireRiskCards();

    renderDepth(data.planting_depth, data.crop);
    renderSeed(data.seed, data.crop);
    renderDataSources(data);

    document.getElementById('plantDays').innerHTML = renderPlantDays(data.plant_days, data.best_days, data.crop);
    document.getElementById('dailyStrip').innerHTML = renderDaily(data.daily);
    renderHistory(data.history, data.climatology, data.daily);

    setupExtendedToggles(data);
    buildResultsNav();

    drawChart(data.hourly);

    document.getElementById('updatedAt').textContent =
      `Updated ${formatUpdatedAt(new Date())}`;
  }

  function buildResultsNav() {
    const nav = document.getElementById('resultsNav');
    if (!nav) return;
    const sections = Array.from(document.querySelectorAll('[data-nav-label]'))
      .filter((s) => s.id && !s.hidden);
    if (sections.length < 2) {
      nav.hidden = true;
      nav.innerHTML = '';
      if (navObserver) { navObserver.disconnect(); navObserver = null; }
      return;
    }
    nav.innerHTML = sections.map((s) =>
      `<a href="#${s.id}" data-target="${s.id}">${escapeHTML(s.dataset.navLabel)}</a>`
    ).join('');
    nav.hidden = false;

    // Smooth-scroll with offset so the sticky nav doesn't cover the heading.
    const headerOffset = 72;
    nav.querySelectorAll('a').forEach((a) => {
      a.addEventListener('click', (ev) => {
        ev.preventDefault();
        const tgt = document.getElementById(a.dataset.target);
        if (!tgt) return;
        const y = tgt.getBoundingClientRect().top + window.scrollY - headerOffset;
        window.scrollTo({ top: y, behavior: 'smooth' });
      });
    });

    // Highlight whichever section currently dominates the viewport.
    if (navObserver) navObserver.disconnect();
    if (typeof IntersectionObserver === 'undefined') return;
    navObserver = new IntersectionObserver((entries) => {
      entries.forEach((en) => {
        if (!en.isIntersecting) return;
        const link = nav.querySelector(`a[data-target="${en.target.id}"]`);
        if (!link) return;
        nav.querySelectorAll('a').forEach((a) => a.classList.remove('is-active'));
        link.classList.add('is-active');
      });
    }, { rootMargin: '-25% 0px -60% 0px', threshold: 0 });
    sections.forEach((s) => navObserver.observe(s));
  }

  document.getElementById('saveBtn').addEventListener('click', () => {
    if (!latest) return;
    window.PlantSafe.saveField({
      lat: latest.location.lat,
      lon: latest.location.lon,
      place: latest.location.place,
      crop: latest.crop.key,
    });
    const btn = document.getElementById('saveBtn');
    btn.textContent = 'Saved ✓';
    btn.disabled = true;
  });

  // ----- share link ---------------------------------------------------------
  document.getElementById('shareBtn').addEventListener('click', () => {
    const url = window.location.href;
    const btn = document.getElementById('shareBtn');
    const label = btn.querySelector('span');
    if (navigator.share) {
      navigator.share({ title: 'PlantSafe Assessment', url }).catch(() => {});
    } else if (navigator.clipboard) {
      navigator.clipboard.writeText(url).then(() => {
        label.textContent = 'Copied!';
        setTimeout(() => { label.textContent = 'Share'; }, 2000);
      });
    }
  });

  // ----- CSV export ---------------------------------------------------------
  document.getElementById('exportCsvBtn').addEventListener('click', () => {
    if (!latest) return;
    const rows = [['Factor', 'Level', 'Headline', 'Metric']];
    (latest.risks || []).forEach(r => {
      rows.push([r.name, r.level, r.headline, r.metric || '']);
    });
    rows.push([]);
    rows.push(['Location', latest.location.place]);
    rows.push(['Crop', latest.crop.label]);
    rows.push(['Recommendation', latest.recommendation]);
    rows.push(['Min Soil Temp 48h (F)', latest.summary.min_soil_temp_f.toFixed(1)]);
    rows.push(['Total Precip 48h (in)', latest.summary.total_precip_in_48h.toFixed(2)]);
    rows.push(['Peak UV 48h', latest.summary.max_uv_48h.toFixed(1)]);
    if (latest.survival && latest.survival.point_pct != null) {
      rows.push(['Survival %', latest.survival.point_pct]);
    }
    if (latest.plant_days) {
      rows.push([]);
      rows.push(['Date', 'Day Score', 'Verdict']);
      latest.plant_days.forEach(d => {
        rows.push([d.date, d.score != null ? d.score : '', d.verdict || '']);
      });
    }
    const csv = rows.map(r => r.map(c => '"' + String(c).replace(/"/g, '""') + '"').join(',')).join('\n');
    const blob = new Blob([csv], { type: 'text/csv' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'plantsafe-' + (latest.location.place || 'report').replace(/[^a-zA-Z0-9]/g, '-') + '.csv';
    a.click();
    URL.revokeObjectURL(a.href);
  });

  // ----- PDF export ---------------------------------------------------------
  const pdfBtn = document.getElementById('exportPdfBtn');
  if (pdfBtn) {
    pdfBtn.addEventListener('click', () => {
      if (!latest) return;
      const pdfParams = new URLSearchParams(apiQs);
      pdfBtn.disabled = true;
      const label = pdfBtn.querySelector('span');
      if (label) label.textContent = 'Generating…';
      fetch(`/api/export/pdf?${pdfParams}`)
        .then(r => {
          if (!r.ok) throw new Error('PDF generation failed');
          return r.blob();
        })
        .then(blob => {
          const a = document.createElement('a');
          a.href = URL.createObjectURL(blob);
          a.download = 'plantsafe-' + (latest.location.place || 'report').replace(/[^a-zA-Z0-9]/g, '-') + '.pdf';
          a.click();
          URL.revokeObjectURL(a.href);
        })
        .catch(() => {
          alert('Could not generate PDF. Please try again.');
        })
        .finally(() => {
          pdfBtn.disabled = false;
          if (label) label.textContent = 'Export PDF';
        });
    });
  }

  function syncCropToggle() {
    if (!cropToggle) return;
    cropToggle.querySelectorAll('.crop-toggle-btn').forEach((btn) => {
      btn.classList.toggle('is-active', btn.dataset.crop === crop);
    });
  }

  if (cropToggle) {
    cropToggle.addEventListener('click', (ev) => {
      const btn = ev.target.closest('.crop-toggle-btn');
      if (!btn || btn.dataset.crop === crop) return;
      crop = btn.dataset.crop;
      apiQs.set('crop', crop);
      // A cultivar belongs to one crop; clear the picker carry-over so the
      // backend doesn't try to look up a corn hybrid in the soybean catalog.
      apiQs.delete('seed_brand');
      apiQs.delete('seed_cultivar');
      const url = new URL(window.location.href);
      url.searchParams.set('crop', crop);
      url.searchParams.delete('seed_brand');
      url.searchParams.delete('seed_cultivar');
      window.history.replaceState(null, '', url);
      syncCropToggle();
      if (window._seedPickerFilterReset) window._seedPickerFilterReset();
      else load();
    });
  }

  document.getElementById('refreshBtn').addEventListener('click', () => {
    const btn = document.getElementById('refreshBtn');
    btn.disabled = true;
    btn.querySelector('span').textContent = 'Refreshing…';
    load();
    // Re-enable shortly after; load() flips the loading panel itself.
    setTimeout(() => {
      btn.disabled = false;
      btn.querySelector('span').textContent = 'Refresh';
    }, 800);
  });

  // ----- seed brand / cultivar picker (results page) -----------------------
  (function initSeedPicker() {
    const seedBrandSelect = document.getElementById('seedBrandSelect');
    const seedList = document.getElementById('seedList');
    const seedListWrap = document.getElementById('seedListWrap');
    const seedSelected = document.getElementById('seedSelected');
    const seedClear = document.getElementById('seedClear');
    if (!seedBrandSelect) return;

    let seedCache = {};
    let activeIdx = -1;

    const allBrandOptions = Array.from(seedBrandSelect.options)
      .filter((o) => o.value)
      .map((o) => ({ value: o.value, text: o.textContent, crop: o.dataset.crop }));

    function filterBrandDropdown() {
      const placeholder = '<option value="">— Select a brand —</option>';
      const opts = allBrandOptions
        .filter((o) => o.crop === crop)
        .map((o) => `<option value="${escapeHTML(o.value)}">${escapeHTML(o.text)}</option>`);
      seedBrandSelect.innerHTML = placeholder + opts.join('');
    }

    function loadSeeds(c) {
      if (seedCache[c]) return Promise.resolve(seedCache[c]);
      return fetch(`/api/seeds?crop=${encodeURIComponent(c)}`)
        .then((r) => r.ok ? r.json() : Promise.reject(new Error('seeds fetch failed')))
        .then((data) => { seedCache[c] = data.items || []; return seedCache[c]; })
        .catch(() => []);
    }

    function renderList(items) {
      activeIdx = -1;
      if (!items.length) {
        seedList.innerHTML = '<li class="seed-empty muted small">No cultivars available for this brand.</li>';
        return;
      }
      seedList.innerHTML = items.map((cv, i) => `
        <li class="seed-item" role="option" data-idx="${i}" tabindex="-1">
          <div class="seed-item-main">
            <span class="seed-cv">${escapeHTML(cv.id)}</span>
          </div>
          <div class="seed-item-sub muted small">${escapeHTML(cv.sub)}</div>
          ${cv.notes ? `<div class="seed-item-notes muted small">${escapeHTML(cv.notes)}</div>` : ''}
        </li>`).join('');
      seedList.dataset.filtered = JSON.stringify(items.map((cv) => [cv.brand, cv.id]));
    }

    function showCultivarsForBrand(brand) {
      if (!brand) { seedListWrap.hidden = true; seedList.innerHTML = ''; return; }
      loadSeeds(crop).then((allItems) => {
        renderList(allItems.filter((cv) => cv.brand === brand));
        seedListWrap.hidden = false;
      });
    }

    function pick(brand, cultivarId) {
      const cv = (seedCache[crop] || []).find((x) => x.brand === brand && x.id === cultivarId);
      if (!cv) return;
      seedSelected.hidden = false;
      seedSelected.innerHTML = `
        <div class="seed-pill">
          <strong>${escapeHTML(cv.brand)}</strong>
          <span>${escapeHTML(cv.id)}</span>
          <span class="seed-pill-sub muted small">${escapeHTML(cv.sub)}</span>
        </div>`;
      seedClear.hidden = false;
      seedListWrap.hidden = true;
      seedBrandSelect.value = '';
      apiQs.set('seed_brand', brand);
      apiQs.set('seed_cultivar', cultivarId);
      const url = new URL(window.location.href);
      url.searchParams.set('seed_brand', brand);
      url.searchParams.set('seed_cultivar', cultivarId);
      window.history.replaceState(null, '', url);
      load();
    }

    function clearPick() {
      seedSelected.hidden = true;
      seedSelected.innerHTML = '';
      seedClear.hidden = true;
      seedBrandSelect.value = '';
      seedListWrap.hidden = true;
      seedList.innerHTML = '';
      apiQs.delete('seed_brand');
      apiQs.delete('seed_cultivar');
      const url = new URL(window.location.href);
      url.searchParams.delete('seed_brand');
      url.searchParams.delete('seed_cultivar');
      window.history.replaceState(null, '', url);
      load();
    }

    seedList.addEventListener('click', (ev) => {
      const li = ev.target.closest('.seed-item');
      if (!li) return;
      const filtered = JSON.parse(seedList.dataset.filtered || '[]');
      const pair = filtered[+li.dataset.idx];
      if (pair) pick(pair[0], pair[1]);
    });

    seedBrandSelect.addEventListener('change', () => {
      showCultivarsForBrand(seedBrandSelect.value);
    });

    seedClear.addEventListener('click', clearPick);

    filterBrandDropdown();

    // Pre-populate if seed params already in URL
    const initBrand = params.get('seed_brand');
    const initCultivar = params.get('seed_cultivar');
    if (initBrand && initCultivar) {
      loadSeeds(crop).then(() => {
        const cv = (seedCache[crop] || []).find((x) => x.brand === initBrand && x.id === initCultivar);
        if (cv) {
          seedSelected.hidden = false;
          seedSelected.innerHTML = `
            <div class="seed-pill">
              <strong>${escapeHTML(cv.brand)}</strong>
              <span>${escapeHTML(cv.id)}</span>
              <span class="seed-pill-sub muted small">${escapeHTML(cv.sub)}</span>
            </div>`;
          seedClear.hidden = false;
        }
      });
    }

    // Expose filter reset for crop toggle — UI-only, caller handles reload
    window._seedPickerFilterReset = function () {
      seedSelected.hidden = true;
      seedSelected.innerHTML = '';
      seedClear.hidden = true;
      seedBrandSelect.value = '';
      seedListWrap.hidden = true;
      seedList.innerHTML = '';
      filterBrandDropdown();
      load();
    };
  })();

  function riskCard(r) {
    const icons = {
      chilling: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2v20M4.93 4.93l14.14 14.14M2 12h20M4.93 19.07l14.14-14.14"/></svg>',
      flooding: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 16c2 0 2-2 4-2s2 2 4 2 2-2 4-2 2 2 4 2M3 20c2 0 2-2 4-2s2 2 4 2 2-2 4-2 2 2 4 2M12 4l3 5h-6l3-5Z"/></svg>',
    };
    const icon = icons[r.key] || '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 8v4M12 16h.01"/></svg>';
    const profile = RISK_PROFILES[r.key];
    const expandable = !!profile;
    const infoBtn = `
      <button type="button" class="risk-info-btn"
              aria-label="How is ${escapeAttr(r.name)} scored?"
              aria-expanded="false"
              data-key="${escapeAttr(r.key)}">
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 8v.01M11 12h1v4h1"/></svg>
      </button>`;
    return `
      <li class="risk-card${expandable ? ' is-expandable' : ''}" data-level="${r.level}" data-key="${escapeAttr(r.key)}">
        ${infoBtn}
        <button type="button" class="risk-summary" aria-expanded="false"${expandable ? '' : ' disabled'}>
          <span class="risk-icon">${icon}</span>
          <div class="risk-body">
            <h3>${escapeHTML(r.name)}</h3>
            <p class="headline">${escapeHTML(r.headline)}</p>
          </div>
          <span class="risk-metric">${escapeHTML(r.metric || '')}</span>
          ${expandable ? '<span class="risk-chevron" aria-hidden="true"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg></span>' : ''}
        </button>
        <div class="risk-detail" hidden>
          <p class="risk-detail-why">${escapeHTML(r.detail)}</p>
          <div class="risk-windows" data-pending="1"></div>
        </div>
      </li>`;
  }

  // ----- methodology popover (lazy-loaded) -------------------------------
  let methodologyPromise = null;
  function loadMethodology() {
    if (!methodologyPromise) {
      methodologyPromise = fetch('/api/methodology')
        .then((r) => r.ok ? r.json() : Promise.reject(new Error('methodology fetch failed')))
        .catch((err) => { methodologyPromise = null; throw err; });
    }
    return methodologyPromise;
  }

  function closeMethodologyPopover() {
    const open = document.querySelector('.risk-methodology-popover');
    if (open) open.remove();
    document.querySelectorAll('.risk-info-btn[aria-expanded="true"]').forEach((b) => {
      b.setAttribute('aria-expanded', 'false');
    });
  }

  function positionPopover(pop, btn) {
    const rect = btn.getBoundingClientRect();
    const popW = Math.min(360, window.innerWidth - 24);
    pop.style.width = popW + 'px';
    // Anchor to the right edge of the button, place below by default.
    let left = rect.right + window.scrollX - popW;
    if (left < 12) left = 12;
    if (left + popW > window.scrollX + window.innerWidth - 12) {
      left = window.scrollX + window.innerWidth - popW - 12;
    }
    let top = rect.bottom + window.scrollY + 8;
    pop.style.left = left + 'px';
    pop.style.top = top + 'px';
    // After mount, flip above the button if the popover would overflow viewport bottom.
    requestAnimationFrame(() => {
      const popRect = pop.getBoundingClientRect();
      if (popRect.bottom > window.innerHeight - 12 && rect.top > popRect.height + 12) {
        pop.style.top = (rect.top + window.scrollY - popRect.height - 8) + 'px';
      }
    });
  }

  function openMethodologyPopover(btn) {
    closeMethodologyPopover();
    const key = btn.dataset.key;
    const pop = document.createElement('div');
    pop.className = 'risk-methodology-popover';
    pop.setAttribute('role', 'dialog');
    pop.setAttribute('aria-label', 'How this risk is scored');
    pop.innerHTML = '<p class="muted small" style="margin:0">Loading…</p>';
    document.body.appendChild(pop);
    positionPopover(pop, btn);
    btn.setAttribute('aria-expanded', 'true');

    loadMethodology().then((data) => {
      const entry = (data.risks || []).find((e) => e.key === key);
      if (!entry) {
        pop.innerHTML = '<p class="muted small" style="margin:0">No methodology entry for this risk.</p>';
        return;
      }
      const rows = (entry.thresholds || []).map(([level, criteria]) => `
        <tr>
          <td><span class="meth-pill" data-level="${escapeAttr(level)}">${escapeHTML(level)}</span></td>
          <td>${escapeHTML(criteria)}</td>
        </tr>`).join('');
      pop.innerHTML = `
        <header class="rmp-head">
          <h4>${escapeHTML(entry.name)} — how it's scored</h4>
          <button type="button" class="rmp-close" aria-label="Close">
            <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M6 6l12 12M6 18L18 6"/></svg>
          </button>
        </header>
        <p class="rmp-summary">${escapeHTML(entry.summary)}</p>
        <table class="rmp-table"><tbody>${rows}</tbody></table>
        <a class="rmp-link" href="/methodology#${escapeAttr(entry.key)}">Read the full methodology &rarr;</a>`;
      pop.querySelector('.rmp-close').addEventListener('click', (ev) => {
        ev.stopPropagation();
        closeMethodologyPopover();
      });
    }).catch(() => {
      pop.innerHTML = '<p class="muted small" style="margin:0">Couldn’t load methodology — try the full page.</p>';
    });
  }

  // Single delegated handler for all info buttons + outside-click + Escape.
  document.addEventListener('click', (ev) => {
    const btn = ev.target.closest('.risk-info-btn');
    if (btn) {
      ev.stopPropagation();
      const isOpen = btn.getAttribute('aria-expanded') === 'true';
      if (isOpen) closeMethodologyPopover();
      else openMethodologyPopover(btn);
      return;
    }
    if (!ev.target.closest('.risk-methodology-popover')) closeMethodologyPopover();
  });
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape') closeMethodologyPopover();
  });

  function wireRiskCards() {
    document.querySelectorAll('.risk-card.is-expandable').forEach((card) => {
      const summary = card.querySelector('.risk-summary');
      const detail = card.querySelector('.risk-detail');
      summary.addEventListener('click', () => {
        const open = card.classList.toggle('is-open');
        summary.setAttribute('aria-expanded', open ? 'true' : 'false');
        detail.hidden = !open;
        if (open && !card.dataset.detailLoaded) {
          loadRiskDetail(card);
          card.dataset.detailLoaded = '1';
        }
      });
    });
  }

  function loadRiskDetail(card) {
    const placeholder = card.querySelector('.risk-windows');
    if (!placeholder) return;
    const scm = latest && latest.scm_forecast;
    if (card.dataset.key === 'maggot' && scm && scm.available && scm.days && scm.days.length) {
      placeholder.outerHTML = renderScmDetail(scm);
      wireScmExtendedToggle(card);
    } else {
      placeholder.innerHTML = renderRiskWindows(card.dataset.key);
    }
  }

  // If the evaluator surfaced a seedcorn-maggot survival forecast but didn't
  // raise an explicit "maggot" risk card, synthesize one so the user still has
  // an entry point to the detailed view.
  function ensureMaggotFromScm(risks, scm) {
    if (!scm || !scm.available || !scm.days || !scm.days.length) return risks;
    if (risks.some((r) => r.key === 'maggot')) return risks;
    const days = scm.days;
    const survPcts = days.map((d) => d.survival_pct).filter((v) => v != null);
    if (!survPcts.length) return risks;
    const worstPct = Math.min(...survPcts);
    const bestPct = Math.max(...survPcts);
    const level = worstPct < 50 ? 'high' : worstPct < 75 ? 'moderate' : 'low';
    return risks.concat([{
      key: 'maggot',
      name: 'Seedcorn maggot',
      level,
      headline: `Survival ranges ${worstPct}–${bestPct}% across the next ${days.length} days.`,
      detail: 'Day-by-day survival probability for newly-planted seed against seedcorn maggot pressure only — combines GDD-based fly activity with soil temperature, soil moisture, and your field’s organic load.',
      metric: `${bestPct}%`,
    }]);
  }

  function wireScmExtendedToggle(card) {
    const btn = card.querySelector('.scm-toggle-btn');
    if (!btn) return;
    const disc = card.querySelector('.scm-extended-actions .extended-disclaimer');
    btn.addEventListener('click', () => {
      const open = card.classList.toggle('is-extended');
      btn.textContent = open ? 'Show 14 days' : 'Show 31 days';
      if (disc) disc.hidden = !open;
    });
  }

  // ----- risk-detail timeline rendering ----------------------------------
  // Each profile picks the metric that most directly drives the evaluator's
  // decision and the threshold the evaluator compares against. The detail
  // panel renders three windows of that metric: prior 30 days from the
  // archive, the 48h evaluation window from hourly forecast, and the next 7
  // days from the daily forecast.

  const RISK_PROFILES = {
    chilling: {
      metric: 'soil_temp',
      threshold: (d) => d.crop.min_soil_temp_f,
      thresholdLabel: (d) => `${d.crop.label}'s ${d.crop.min_soil_temp_f}°F floor`,
      direction: 'above',
    },
    flooding: {
      metric: 'precip_daily', threshold: () => 1.0,
      thresholdLabel: () => 'Caution above 1.0" / day', direction: 'below',
    },
    antecedent: {
      metric: 'precip_cum', threshold: () => 4.0,
      thresholdLabel: () => 'Profile loaded above ~4" / 30d', direction: 'below',
    },
    frost: {
      metric: 'air_min', threshold: (d) => d.crop.frost_air_temp_f,
      thresholdLabel: (d) => `${d.crop.label}'s ${d.crop.frost_air_temp_f}°F frost floor`,
      direction: 'above',
    },
    crusting: {
      metric: 'precip_daily', threshold: () => 0.5,
      thresholdLabel: () => 'Crusting risk above 0.5" / day with hot drying',
      direction: 'below',
    },
    pythium: {
      metric: 'soil_temp', threshold: () => 55,
      thresholdLabel: () => 'P. ultimum aggressive below 55°F + saturated',
      direction: 'above',
    },
    phytophthora: {
      metric: 'soil_temp', threshold: () => 60,
      thresholdLabel: () => 'P. sojae active above 60°F + saturated',
      direction: 'below',
    },
    maggot: {
      metric: 'soil_temp', threshold: () => 65,
      thresholdLabel: () => 'Egg-laying favored below 65°F damp',
      direction: 'above',
    },
    wireworm: {
      metric: 'soil_temp', threshold: () => 65,
      thresholdLabel: () => 'Active feeding below 65°F damp',
      direction: 'above',
    },
    slugs: {
      metric: 'air_temp', threshold: () => 65,
      thresholdLabel: () => 'Slug activity favored below 65°F humid',
      direction: 'above',
    },
    cutworm: {
      metric: 'air_temp', threshold: () => 50,
      thresholdLabel: () => 'GDD base 50°F drives larval development',
      direction: 'above',
    },
    leaf_beetle: {
      metric: 'air_min', threshold: () => 32,
      thresholdLabel: () => 'Frost nights below 32°F kill overwintering adults',
      direction: 'below',
    },
  };

  function renderRiskWindows(key) {
    const profile = RISK_PROFILES[key];
    if (!profile || !latest) return '';
    const ctx = { data: latest, crop: latest.crop };
    const series = METRIC_EXTRACTORS[profile.metric](latest);
    const threshold = profile.threshold(ctx);
    const tLabel = profile.thresholdLabel(ctx);
    const dir = profile.direction;

    return [
      windowCard('Past 30 days', series.prior, series.unit, threshold, tLabel, dir, series.aggregate, 'daily'),
      windowCard('Past 7 days', series.now, series.unit, threshold, tLabel, dir, series.aggregate, 'daily'),
      windowCard('Next 7 days', series.next, series.unit, threshold, tLabel, dir, series.aggregate, 'daily'),
    ].join('');
  }

  function windowCard(title, points, unit, threshold, tLabel, direction, aggregate, granularity) {
    const valid = points.filter((p) => p.v != null && !Number.isNaN(p.v));
    if (!valid.length) {
      return `
        <div class="risk-window">
          <h4>${escapeHTML(title)}</h4>
          <div class="rw-empty muted small">No data for this window.</div>
        </div>`;
    }
    const headline = aggregateValue(valid.map((p) => p.v), aggregate);
    const status = breachStatus(valid, threshold, direction);
    const headlineLabel = aggregateLabel(aggregate);
    const formattedHead = formatVal(headline, unit);
    const subText = subtitleFor(valid, threshold, direction, unit, aggregate);
    const spark = sparkline(valid, threshold, direction, granularity);
    return `
      <div class="risk-window" data-status="${status}">
        <div class="rw-head">
          <h4>${escapeHTML(title)}</h4>
          <span class="rw-agg muted small">${headlineLabel}</span>
        </div>
        <div class="rw-value">${formattedHead}</div>
        ${spark}
        <div class="rw-sub muted small">${escapeHTML(subText)}</div>
        <div class="rw-thresh muted small">${escapeHTML(tLabel)}</div>
      </div>`;
  }

  // ----- per-metric series extractors ------------------------------------

  const METRIC_EXTRACTORS = {
    soil_temp: (data) => ({
      unit: '°F',
      aggregate: 'min',
      prior: zipSeries(data.history_series?.time, data.history_series?.soil_f),
      now: zipSeries(data.history_series?.time, data.history_series?.soil_f).slice(-7),
      next: (data.plant_days || []).slice(0, 7).map((d) => ({
        t: d.date, v: d.conditions?.avg_soil_temp_f,
      })),
    }),
    air_min: (data) => ({
      unit: '°F',
      aggregate: 'min',
      prior: zipSeries(data.history_series?.time, data.history_series?.tmin_f),
      now: zipSeries(data.history_series?.time, data.history_series?.tmin_f).slice(-7),
      next: zipSeries(data.daily?.time?.slice(0, 7), data.daily?.tmin_f?.slice(0, 7)),
    }),
    air_temp: (data) => {
      const tmin = data.history_series?.tmin_f || [];
      const tmax = data.history_series?.tmax_f || [];
      const meanPrior = tmin.map((lo, i) => (lo != null && tmax[i] != null) ? (lo + tmax[i]) / 2 : null);
      const dTmin = data.daily?.tmin_f || [];
      const dTmax = data.daily?.tmax_f || [];
      const meanNext = dTmin.slice(0, 7).map((lo, i) => (lo != null && dTmax[i] != null) ? (lo + dTmax[i]) / 2 : null);
      return {
        unit: '°F',
        aggregate: 'mean',
        prior: zipSeries(data.history_series?.time, meanPrior),
        now: zipSeries(data.history_series?.time, meanPrior).slice(-7),
        next: zipSeries((data.daily?.time || []).slice(0, 7), meanNext),
      };
    },
    precip_daily: (data) => ({
      unit: '"',
      aggregate: 'sum',
      prior: zipSeries(data.history_series?.time, data.history_series?.precip_in),
      now: zipSeries(data.history_series?.time, data.history_series?.precip_in).slice(-7),
      next: zipSeries(data.daily?.time?.slice(0, 7), data.daily?.precip_in?.slice(0, 7)),
    }),
    precip_cum: (data) => {
      const prior = runningSum(zipSeries(data.history_series?.time, data.history_series?.precip_in));
      const nowSeries = runningSum(zipSeries(data.history_series?.time, data.history_series?.precip_in).slice(-7));
      const nextSeries = runningSum(zipSeries(data.daily?.time?.slice(0, 7), data.daily?.precip_in?.slice(0, 7)));
      return { unit: '"', aggregate: 'last', prior, now: nowSeries, next: nextSeries };
    },
  };

  function zipSeries(times, values) {
    if (!times || !values) return [];
    return times.map((t, i) => ({ t, v: values[i] != null ? Number(values[i]) : null }));
  }

  function dailyBucketsFromHourly(times, values, n) {
    if (!times || !values) return [];
    const out = [];
    const len = Math.min(times.length, values.length, n);
    let dayKey = null, sum = 0, count = 0, dayStart = null;
    for (let i = 0; i < len; i++) {
      const k = (times[i] || '').slice(0, 10);
      if (k !== dayKey) {
        if (dayKey != null) out.push({ t: dayStart, v: count ? sum : null });
        dayKey = k; sum = 0; count = 0; dayStart = times[i];
      }
      const v = values[i];
      if (v != null) { sum += Number(v); count++; }
    }
    if (dayKey != null) out.push({ t: dayStart, v: count ? sum : null });
    return out;
  }

  function runningSum(points, start = 0) {
    let acc = start;
    return points.map((p) => {
      if (p.v != null) acc += p.v;
      return { t: p.t, v: acc };
    });
  }

  function aggregateValue(vals, kind) {
    if (!vals.length) return null;
    if (kind === 'sum') return vals.reduce((a, b) => a + b, 0);
    if (kind === 'mean') return vals.reduce((a, b) => a + b, 0) / vals.length;
    if (kind === 'max') return Math.max(...vals);
    if (kind === 'last') return vals[vals.length - 1];
    return Math.min(...vals);  // default 'min'
  }

  function aggregateLabel(kind) {
    return ({ sum: 'total', mean: 'avg', max: 'peak', last: 'cumulative', min: 'low' }[kind] || '');
  }

  function formatVal(v, unit) {
    if (v == null) return '—';
    if (unit === '°F') return `${Math.round(v)}°F`;
    if (unit === '"')  return `${v.toFixed(2)}"`;
    return `${v.toFixed(1)} ${unit}`;
  }

  function breachStatus(points, threshold, direction) {
    if (threshold == null) return 'neutral';
    const breach = points.some((p) => direction === 'above'
      ? p.v < threshold
      : p.v > threshold);
    return breach ? 'breach' : 'ok';
  }

  function subtitleFor(points, threshold, direction, unit, aggregate) {
    if (threshold == null) return '';
    const breaches = points.filter((p) => direction === 'above'
      ? p.v < threshold
      : p.v > threshold);
    if (!breaches.length) {
      const word = direction === 'above' ? 'stayed at or above' : 'stayed at or below';
      return `${points.length}/${points.length} ${aggregate === 'sum' ? 'days' : 'reads'} ${word} ${formatVal(threshold, unit)}`;
    }
    const word = direction === 'above' ? 'below' : 'above';
    return `${breaches.length} ${breaches.length === 1 ? 'reading' : 'readings'} ${word} ${formatVal(threshold, unit)}`;
  }

  function sparkline(points, threshold, direction, granularity) {
    const W = 200, H = 48, PAD = 4;
    const vals = points.map((p) => p.v);
    let lo = Math.min(...vals);
    let hi = Math.max(...vals);
    if (threshold != null) { lo = Math.min(lo, threshold); hi = Math.max(hi, threshold); }
    if (hi - lo < 0.001) { hi = lo + 1; }
    const range = hi - lo;
    const xStep = (W - PAD * 2) / Math.max(1, points.length - 1);
    const yFor = (v) => H - PAD - ((v - lo) / range) * (H - PAD * 2);

    const path = points.map((p, i) => {
      const x = PAD + i * xStep;
      const y = yFor(p.v);
      return `${i === 0 ? 'M' : 'L'}${x.toFixed(1)} ${y.toFixed(1)}`;
    }).join(' ');

    const fillPath = `${path} L${(PAD + (points.length - 1) * xStep).toFixed(1)} ${(H - PAD).toFixed(1)} L${PAD} ${(H - PAD).toFixed(1)} Z`;

    let threshLine = '';
    if (threshold != null) {
      const ty = yFor(threshold);
      threshLine = `<line x1="${PAD}" y1="${ty.toFixed(1)}" x2="${(W - PAD).toFixed(1)}" y2="${ty.toFixed(1)}" class="spark-thresh"/>`;
    }

    const dots = points.map((p, i) => {
      const x = PAD + i * xStep;
      const y = yFor(p.v);
      const breach = threshold != null && (direction === 'above' ? p.v < threshold : p.v > threshold);
      return `<circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="${breach ? 2.2 : 1.4}" class="spark-dot${breach ? ' is-breach' : ''}"/>`;
    }).join('');

    return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true">
      <path d="${fillPath}" class="spark-fill"/>
      ${threshLine}
      <path d="${path}" class="spark-line"/>
      ${dots}
    </svg>`;
  }


  function renderPlantDays(days, best, crop) {
    if (!days || !days.length) return '<p class="muted">No daily plant scoring available.</p>';
    const bestSet = new Set((best || []).map((b) => b.date));
    const soilFloor = crop?.min_soil_temp_f;
    const frostFloor = crop?.frost_air_temp_f;
    return days.map((d) => {
      const date = parseLocalDate(d.date);
      const dow = date.toLocaleDateString(undefined, { weekday: 'short' });
      const dateLabel = date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
      const tag = bestSet.has(d.date) ? '<span class="best-pill">Best</span>' : '';
      const reasons = (d.top_risks || []).map((r) =>
        `<span class="reason" data-level="${r.level}">${escapeHTML(r.name)}</span>`
      ).join('') || '<span class="reason" data-level="low">All clear</span>';
      const c = d.conditions || {};
      const soilState = c.min_soil_temp_f == null ? ''
        : c.min_soil_temp_f < soilFloor - 3 ? 'high'
        : c.min_soil_temp_f < soilFloor ? 'moderate' : 'low';
      const frostState = c.min_air_temp_f == null ? ''
        : c.min_air_temp_f <= frostFloor - 4 ? 'high'
        : c.min_air_temp_f <= frostFloor ? 'moderate' : 'low';
      const rainState = c.precip_48h_in == null ? ''
        : c.precip_48h_in > 2.0 ? 'high'
        : c.precip_48h_in > 1.0 ? 'moderate' : 'low';
      const satState = c.sat_hours_96h == null ? ''
        : c.sat_hours_96h > 48 ? 'high'
        : c.sat_hours_96h > 24 ? 'moderate' : 'low';
      const conditions = `
        <dl class="pd-conditions">
          <div data-level="${soilState}" title="Min soil temp in the first 48h after planting (floor: ${soilFloor}°F)">
            <dt>Soil min</dt>
            <dd>${c.min_soil_temp_f != null ? c.min_soil_temp_f.toFixed(0) + '°F' : '—'}</dd>
          </div>
          <div data-level="${frostState}" title="Min air temp during the emergence window (floor: ${frostFloor}°F)">
            <dt>Air low</dt>
            <dd>${c.min_air_temp_f != null ? c.min_air_temp_f.toFixed(0) + '°F' : '—'}</dd>
          </div>
          <div data-level="${rainState}" title="Total precipitation in the 48h after planting">
            <dt>Rain 48h</dt>
            <dd>${c.precip_48h_in != null ? c.precip_48h_in.toFixed(2) + '"' : '—'}</dd>
          </div>
          <div data-level="${satState}" title="Hours the topsoil stays above field capacity (96h)">
            <dt>Sat hrs</dt>
            <dd>${c.sat_hours_96h != null ? c.sat_hours_96h + 'h' : '—'}</dd>
          </div>
        </dl>`;
      const climateCls = d.is_climate ? ' is-climate' : '';
      const climateBadge = d.is_climate
        ? '<span class="climate-badge" title="Projected from prior-year climate normals — not from a live forecast">climate avg</span>'
        : '';
      return `
        <div class="plant-day${climateCls}" data-level="${d.level}">
          <div class="pd-head">
            <div>
              <div class="dow">${dow} ${tag}</div>
              <div class="date">${dateLabel}</div>
              ${climateBadge}
            </div>
            <div class="pd-score">${d.score}</div>
          </div>
          <div class="pd-verdict">${escapeHTML(d.verdict)}</div>
          ${conditions}
          <div class="pd-reasons">${reasons}</div>
        </div>`;
    }).join('');
  }

  function renderVerdictConfidence(data) {
    const main = document.querySelector('#verdict .verdict-main');
    if (!main) return;
    let pill = document.getElementById('verdictConfidence');
    if (!pill) {
      pill = document.createElement('div');
      pill.id = 'verdictConfidence';
      pill.className = 'verdict-confidence';
      main.appendChild(pill);
    }
    const surv = data.survival;
    const conf = data.forecast_confidence;
    if (!surv && !conf) { pill.innerHTML = ''; return; }

    const range = surv && surv.low_pct != null && surv.high_pct != null
      ? `${surv.low_pct}–${surv.high_pct}%`
      : (surv && surv.point_pct != null ? `${surv.point_pct}%` : '—');
    const point = surv && surv.point_pct != null ? `${surv.point_pct}%` : '—';
    const label = conf && conf.label ? conf.label : '—';
    const tone = label === 'high' ? 'good' : (label === 'low' ? 'warn' : '');
    const drivers = (conf && conf.drivers) || [];

    pill.dataset.tone = tone;
    pill.innerHTML = `
      <div class="vc-row">
        <span class="vc-key">Survival probability (today)</span>
        <span class="vc-val">${point} <span class="muted">· interval ${range}</span></span>
      </div>
      <div class="vc-row">
        <span class="vc-key">Forecast confidence</span>
        <span class="vc-val">${escapeHTML(label[0] ? label[0].toUpperCase() + label.slice(1) : '—')}${conf && conf.scalar != null ? ` <span class="muted">(${(conf.scalar * 100).toFixed(0)}/100)</span>` : ''}</span>
      </div>
      ${drivers.length ? `<ul class="vc-drivers">${drivers.map((d) => `<li>${escapeHTML(d)}</li>`).join('')}</ul>` : ''}
    `;
  }

  function renderSeed(seed, crop) {
    const panel = document.getElementById('seedPanel');
    const root = document.getElementById('seedContent');
    if (!panel || !root) return;
    if (!seed || !seed.brand) {
      panel.hidden = true;
      root.innerHTML = '';
      return;
    }
    panel.hidden = false;

    const traits = (seed.traits || []).map((t) =>
      `<span class="seed-trait">${escapeHTML(t)}</span>`).join('') || '';

    const stats = [];
    if (seed.rm != null)            stats.push(['Maturity', `${seed.rm} ${crop?.key === 'corn' ? 'day' : 'group'}`]);
    if (seed.cold_tolerance)        stats.push(['Cold tolerance', cap(seed.cold_tolerance)]);
    if (seed.emergence_score != null) stats.push(['Stress emergence', `${seed.emergence_score}/9`]);
    if (seed.phytophthora)          stats.push(['Phytophthora', seed.phytophthora]);
    if (seed.scn_source)            stats.push(['SCN source', seed.scn_source]);
    if (seed.idc != null)           stats.push(['IDC score', `${seed.idc}/9`]);

    const statsHtml = `
      <dl class="seed-stats">
        ${stats.map(([k, v]) =>
          `<div><dt>${escapeHTML(k)}</dt><dd>${escapeHTML(String(v))}</dd></div>`
        ).join('')}
      </dl>`;

    const diffs = seed.threshold_diffs || {};
    const diffLabels = {
      min_soil_temp_f: 'Soil-temp floor',
      preferred_soil_temp_f: 'Preferred soil temp',
      frost_air_temp_f: 'Frost air floor',
      phytophthora_sensitive: 'Phytophthora penalised',
    };
    const diffRows = Object.keys(diffs).map((k) => {
      const d = diffs[k];
      const fmt = (v) => typeof v === 'number' ? `${v}°F` : (v === true ? 'yes' : v === false ? 'no' : '—');
      return `
        <tr>
          <td>${escapeHTML(diffLabels[k] || k)}</td>
          <td><span class="muted">${fmt(d.base)}</span></td>
          <td><strong>${fmt(d.tailored)}</strong></td>
        </tr>`;
    }).join('');
    const diffsHtml = diffRows
      ? `<table class="seed-diffs"><thead><tr><th>Threshold</th><th>Crop default</th><th>Tailored</th></tr></thead><tbody>${diffRows}</tbody></table>`
      : '<p class="muted small seed-no-diffs">Cultivar trait class matches the crop defaults — no threshold shifts applied.</p>';

    const notes = (seed.tailoring_notes || []).map((n) =>
      `<li>${formatMarkdownBold(n)}</li>`).join('');
    const notesHtml = notes
      ? `<div class="seed-notes"><h4>What changed for this cultivar</h4><ul>${notes}</ul></div>`
      : '';

    const blurb = seed.notes
      ? `<p class="seed-blurb">${escapeHTML(seed.notes)}</p>`
      : '';

    root.innerHTML = `
      <header class="seed-card-head">
        <div>
          <p class="seed-eyebrow muted small">${escapeHTML((crop?.label || '').toUpperCase())}</p>
          <h3 class="seed-title">${escapeHTML(seed.brand)} · ${escapeHTML(seed.cultivar_id)}</h3>
        </div>
        <div class="seed-traits">${traits}</div>
      </header>
      ${blurb}
      ${statsHtml}
      ${diffsHtml}
      ${notesHtml}
      <p class="muted small seed-foot">All risk evaluators ran against the tailored thresholds above. Choosing a different cultivar on the dashboard re-runs the model.</p>
    `;
  }

  function cap(s) { return s ? s.charAt(0).toUpperCase() + s.slice(1) : ''; }

  // Allows our short tailoring notes to use **bold** for the changed values.
  function formatMarkdownBold(s) {
    return escapeHTML(s).replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
  }

  function renderDataSources(data) {
    const panel = document.getElementById('sourcesPanel');
    const root = document.getElementById('sourcesContent');
    if (!panel || !root) return;
    const ds = data.data_sources;
    if (!ds) { panel.hidden = true; return; }
    panel.hidden = false;

    const cards = [];

    // 0. Forecast confidence — first card so the user sees it before details.
    const fc = ds.forecast_confidence;
    if (fc && fc.available && fc.label) {
      const tone = fc.label === 'high' ? 'good' : (fc.label === 'low' ? 'warn' : '');
      const weak = (fc.weak_signals || []).length
        ? ` Weak signals: ${(fc.weak_signals || []).map(escapeHTML).join(', ')}.`
        : '';
      cards.push(`
        <article class="src-card" data-tone="${tone}">
          <header class="src-head">
            <h3>Forecast confidence</h3>
            <span class="src-link muted">aggregate</span>
          </header>
          <p class="src-headline">${escapeHTML(fc.label[0].toUpperCase() + fc.label.slice(1))} confidence (${(fc.scalar * 100).toFixed(0)}/100)</p>
          <dl class="src-stats">
            <div><dt>Forward agreement</dt><dd>${escapeHTML(fc.agreement_forward || '—')}</dd></div>
            <div><dt>Recent agreement</dt><dd>${escapeHTML(fc.agreement_recent || '—')}</dd></div>
            <div><dt>Ensemble σ (tmin)</dt><dd>${fc.ensemble_spread_f != null ? `${fc.ensemble_spread_f.toFixed(1)}°F` : '—'}</dd></div>
            <div><dt>Ensemble σ (precip)</dt><dd>${fc.ensemble_precip_spread_in != null ? `${fc.ensemble_precip_spread_in.toFixed(2)}"` : '—'}</dd></div>
          </dl>
          <p class="src-foot muted small">Aggregates Open-Meteo↔NWS, Open-Meteo↔NASA POWER, and ensemble dispersion.${weak}</p>
        </article>`);
    }

    // 0b. Ensemble forecast spread — per-day frost and chilling probability.
    const ens = ds.ensemble_forecast;
    if (ens && ens.available && (ens.daily || []).length) {
      const days = ens.daily.slice(0, 7);
      const rows = days.map((d) => {
        const dt = parseLocalDate(d.date);
        const lbl = dt.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
        const fp = d.frost_prob != null ? `${(d.frost_prob * 100).toFixed(0)}%` : '—';
        const cp = d.chilling_prob != null ? `${(d.chilling_prob * 100).toFixed(0)}%` : '—';
        const wp = d.wet_prob != null ? `${(d.wet_prob * 100).toFixed(0)}%` : '—';
        const tminStd = d.tmin_std_f != null ? `±${d.tmin_std_f.toFixed(1)}` : '—';
        const tmaxStd = d.tmax_std_f != null ? `±${d.tmax_std_f.toFixed(1)}` : '—';
        return `<tr><td>${lbl}</td><td>${fp}</td><td>${cp}</td><td>${wp}</td><td>${tminStd} / ${tmaxStd}</td></tr>`;
      }).join('');
      const headlineFreeze = days.find((d) => d.frost_prob != null && d.frost_prob >= 0.3);
      const headlineChill = days.find((d) => d.chilling_prob != null && d.chilling_prob >= 0.3);
      const tone = (headlineFreeze || headlineChill) ? 'warn' : 'good';
      const headline = headlineFreeze
        ? `Ensemble shows ≥30% freeze on at least one day in the next 7.`
        : headlineChill
          ? `Ensemble shows ≥30% imbibitional-chilling soil on at least one day in the next 7.`
          : `Ensemble members agree on a non-stress next 7 days.`;
      cards.push(`
        <article class="src-card" data-tone="${tone}">
          <header class="src-head">
            <h3>Ensemble forecast (${ens.members || 0} members)</h3>
            <a class="src-link" href="${escapeAttr(ds.ensemble_forecast.url || 'https://open-meteo.com/en/docs/ensemble-api')}" target="_blank" rel="noopener">Open-Meteo Ensemble ↗</a>
          </header>
          <p class="src-headline">${escapeHTML(headline)}</p>
          <p class="src-sub muted small">Models: ${(ens.models || []).join(', ')}</p>
          <details class="src-details"><summary>Per-day probabilities</summary>
            <table class="src-table">
              <thead><tr><th>Date</th><th>P[freeze]</th><th>P[chilling]</th><th>P[≥0.5" rain]</th><th>σ tmin / tmax</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </details>
        </article>`);
    } else if (ens) {
      cards.push(unavailableCard('Ensemble forecast', 'Open-Meteo Ensemble',
        ens.url, 'Ensemble service unavailable for this point.'));
    }

    // 0c. NASA POWER recent actuals + three-source agreement.
    const ra = ds.recent_actuals_cross_check;
    if (ra && ra.available && (ra.daily || []).length) {
      const tone = ra.agreement === 'strong' ? 'good'
                : ra.agreement === 'fair' ? '' : 'warn';
      const headline = ra.agreement === 'strong'
        ? `Open-Meteo Archive and NASA POWER agree on the last week.`
        : ra.agreement === 'fair'
          ? `Reanalyses agree on temperature, modest precip drift.`
          : `Reanalyses disagree on the last week — antecedent saturation is uncertain.`;
      const rows = (ra.days || []).slice(-7).map((d) => {
        const dt = parseLocalDate(d.date);
        const lbl = dt.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
        const f = (v) => v == null ? '—' : `${v.toFixed(0)}°`;
        const p = (v) => v == null ? '—' : `${v.toFixed(2)}"`;
        const dev = (v, unit) => v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(unit === '°' ? 0 : 2)}${unit}`;
        return `<tr>
          <td>${lbl}</td>
          <td>${f(d.open_meteo_tmin_f)} / ${f(d.open_meteo_tmax_f)}</td>
          <td>${f(d.power_tmin_f)} / ${f(d.power_tmax_f)}</td>
          <td>${p(d.open_meteo_precip_in)} / ${p(d.power_precip_in)}</td>
          <td>${dev(d.tmin_dev_f, '°')} / ${dev(d.tmax_dev_f, '°')} / ${dev(d.precip_dev_in, '"')}</td>
        </tr>`;
      }).join('');
      cards.push(`
        <article class="src-card" data-tone="${tone}">
          <header class="src-head">
            <h3>Recent-actuals cross-check</h3>
            <a class="src-link" href="${escapeAttr(ra.url || 'https://power.larc.nasa.gov/')}" target="_blank" rel="noopener">NASA POWER ↗</a>
          </header>
          <p class="src-headline">${escapeHTML(headline)}</p>
          <p class="src-sub muted small">Mean dev: tmin ${ra.mean_dev_tmin_f != null ? `${ra.mean_dev_tmin_f.toFixed(1)}°F` : '—'} · tmax ${ra.mean_dev_tmax_f != null ? `${ra.mean_dev_tmax_f.toFixed(1)}°F` : '—'} · precip ${ra.mean_dev_precip_in != null ? `${ra.mean_dev_precip_in.toFixed(2)}"` : '—'}</p>
          <details class="src-details"><summary>Day-by-day comparison</summary>
            <table class="src-table">
              <thead><tr><th>Date</th><th>OM lo/hi</th><th>POWER lo/hi</th><th>OM rain / POWER rain</th><th>Δ lo / Δ hi / Δ p</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </details>
        </article>`);
    } else if (ra) {
      cards.push(unavailableCard('Recent-actuals cross-check', 'NASA POWER',
        ra.url, 'NASA POWER reanalysis unavailable for this point.'));
    }

    // 0d. Topography / ponding risk.
    const topo = ds.topography;
    if (topo && topo.available && topo.data) {
      const t = topo.data;
      const tone = t.ponding_risk === 'high' ? 'warn'
                : t.ponding_risk === 'low' ? 'good' : '';
      const concSign = t.concavity_m >= 0 ? '+' : '';
      cards.push(`
        <article class="src-card" data-tone="${tone}">
          <header class="src-head">
            <h3>Topography &amp; ponding</h3>
            <a class="src-link" href="${escapeAttr(topo.url)}" target="_blank" rel="noopener">Open-Meteo Elevation ↗</a>
          </header>
          <p class="src-headline">Ponding risk: ${escapeHTML(t.ponding_risk)}</p>
          <dl class="src-stats">
            <div><dt>Center elev.</dt><dd>${t.center_elev_m.toFixed(1)} m</dd></div>
            <div><dt>Mean neighbour elev.</dt><dd>${t.mean_neighbor_elev_m.toFixed(1)} m</dd></div>
            <div><dt>Concavity</dt><dd>${concSign}${t.concavity_m.toFixed(2)} m</dd></div>
            <div><dt>Slope</dt><dd>${t.slope_m_per_km.toFixed(1)} m/km</dd></div>
          </dl>
          <p class="src-foot muted small">Center sits ${t.concavity_m >= 0 ? 'below' : 'above'} its 8 neighbours by ${Math.abs(t.concavity_m).toFixed(2)} m on a ${t.slope_m_per_km.toFixed(1)} m/km slope. Bowl-shaped microsites pond water beyond what the modeled saturation can predict.</p>
        </article>`);
    } else if (topo) {
      cards.push(unavailableCard('Topography & ponding', 'Open-Meteo Elevation',
        topo.url, 'Elevation lookup unavailable for this point.'));
    }


    // 1. Soil profile (SSURGO)
    const soil = ds.soil_profile;
    if (soil && soil.available && soil.data) {
      const s = soil.data;
      const drainTone = /poorly drained/i.test(s.drainage_class || '') ? 'warn'
                       : /well drained/i.test(s.drainage_class || '') ? 'good' : '';
      const texture = s.texture_class || '—';
      const om = s.organic_matter_pct != null ? `${s.organic_matter_pct.toFixed(1)}%` : '—';
      const fines = (s.sand_pct != null && s.silt_pct != null && s.clay_pct != null)
        ? `${s.sand_pct.toFixed(0)}/${s.silt_pct.toFixed(0)}/${s.clay_pct.toFixed(0)}` : '—';
      cards.push(`
        <article class="src-card" data-tone="${drainTone}">
          <header class="src-head">
            <h3>Soil profile</h3>
            <a class="src-link" href="${escapeAttr(soil.url)}" target="_blank" rel="noopener">USDA SSURGO ↗</a>
          </header>
          <p class="src-headline">${escapeHTML(s.map_unit || s.component || 'Soil mapped')}</p>
          <dl class="src-stats">
            <div><dt>Drainage</dt><dd>${escapeHTML(s.drainage_class || '—')}</dd></div>
            <div><dt>Hydrologic group</dt><dd>${escapeHTML(s.hydrologic_group || '—')}</dd></div>
            <div><dt>Texture</dt><dd>${escapeHTML(texture)}</dd></div>
            <div><dt>Sand / silt / clay</dt><dd>${fines}</dd></div>
            <div><dt>Organic matter</dt><dd>${om}</dd></div>
            <div><dt>Avail. water cap.</dt><dd>${s.available_water_capacity != null ? s.available_water_capacity.toFixed(2) : '—'}</dd></div>
          </dl>
          <p class="src-foot muted small">Folded into Phytophthora drainage, Pythium texture, antecedent buffer, and crusting.</p>
        </article>`);
    } else if (soil) {
      cards.push(unavailableCard('Soil profile', 'USDA SSURGO',
        soil.url, 'Outside SSURGO coverage or service offline.'));
    }

    // 2. Forecast cross-check (Open-Meteo vs NWS)
    const xc = ds.forecast_cross_check;
    if (xc && xc.available) {
      const tone = xc.agreement === 'strong' ? 'good'
                : xc.agreement === 'fair' ? '' : 'warn';
      const headline = xc.agreement === 'strong'
        ? `Open-Meteo and NWS agree closely`
        : xc.agreement === 'fair'
          ? `Models broadly agree (mean ${xc.mean_dev_f}°F dev)`
          : `Models disagree noticeably (max ${xc.max_dev_f}°F dev)`;
      const rows = (xc.days || []).slice(0, 5).map((d) => {
        const date = parseLocalDate(d.date);
        const lbl = date.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
        const fmtDev = (v) => v == null ? '—' : (v >= 0 ? `+${v.toFixed(0)}` : v.toFixed(0));
        const fmt = (v) => v == null ? '—' : `${v.toFixed(0)}°`;
        const fmtPrecip = (om, pop) => {
          const omS = om == null ? '—' : `${om.toFixed(2)}"`;
          const popS = pop == null ? '—' : `${pop}%`;
          return `${omS} / ${popS}`;
        };
        const flag = d.precip_disagreement ? ' ⚠' : '';
        return `<tr>
          <td>${lbl}</td>
          <td>${fmt(d.open_meteo_tmax_f)} / ${fmt(d.open_meteo_tmin_f)}</td>
          <td>${fmt(d.nws_tmax_f)} / ${fmt(d.nws_tmin_f)}</td>
          <td>${fmtDev(d.tmax_dev_f)} / ${fmtDev(d.tmin_dev_f)}</td>
          <td>${fmtPrecip(d.open_meteo_precip_in, d.nws_precip_pop)}${flag}</td>
        </tr>`;
      }).join('');
      cards.push(`
        <article class="src-card" data-tone="${tone}">
          <header class="src-head">
            <h3>Forecast cross-check</h3>
            <a class="src-link" href="${escapeAttr(xc.url || ds.forecast_cross_check.url)}" target="_blank" rel="noopener">NWS ↗</a>
          </header>
          <p class="src-headline">${escapeHTML(headline)}</p>
          <p class="src-sub muted small">NWS office ${escapeHTML(xc.office || '—')} · mean dev ${xc.mean_dev_f}°F · max ${xc.max_dev_f}°F over next ${(xc.days || []).length}d${xc.precip_disagreement_days ? ` · ${xc.precip_disagreement_days} day${xc.precip_disagreement_days === 1 ? '' : 's'} POP/precip mismatch ⚠` : ''}</p>
          <details class="src-details"><summary>Day-by-day comparison</summary>
            <table class="src-table">
              <thead><tr><th>Date</th><th>Open-Meteo (hi/lo)</th><th>NWS (hi/lo)</th><th>Δ (hi/lo)</th><th>OM rain / NWS POP</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </details>
        </article>`);
    } else if (ds.forecast_cross_check) {
      cards.push(unavailableCard('Forecast cross-check', 'NWS',
        ds.forecast_cross_check.url, 'NWS forecast unavailable for this point.'));
    }

    // 3. NWS active alerts (flood/freeze watches & warnings)
    const al = ds.weather_alerts;
    if (al && al.available) {
      if (al.count > 0) {
        const tone = (al.any_flood || al.any_freeze) ? 'warn' : '';
        const headline = al.count === 1
          ? `1 active NWS alert at this point`
          : `${al.count} active NWS alerts at this point`;
        const items = (al.alerts || []).map((a) => {
          const expires = a.expires ? ` · expires ${formatAlertExpires(a.expires)}` : '';
          const sev = a.severity ? ` (${escapeHTML(a.severity)})` : '';
          return `<li><strong>${escapeHTML(a.event)}</strong>${sev}${expires}<br><span class="muted small">${escapeHTML(a.headline || a.area_desc || '')}</span></li>`;
        }).join('');
        cards.push(`
          <article class="src-card" data-tone="${tone}">
            <header class="src-head">
              <h3>Active weather alerts</h3>
              <a class="src-link" href="${escapeAttr(al.url)}" target="_blank" rel="noopener">NWS ↗</a>
            </header>
            <p class="src-headline">${escapeHTML(headline)}</p>
            <ul class="src-list">${items}</ul>
            <p class="src-foot muted small">Flood watches/warnings escalate the flooding evaluator; frost/freeze advisories escalate the frost evaluator.</p>
          </article>`);
      } else {
        cards.push(`
          <article class="src-card" data-tone="good">
            <header class="src-head">
              <h3>Active weather alerts</h3>
              <a class="src-link" href="${escapeAttr(al.url)}" target="_blank" rel="noopener">NWS ↗</a>
            </header>
            <p class="src-headline">No active NWS alerts at this point.</p>
            <p class="src-sub muted small">Frost, freeze, flood, and severe-weather alerts are checked live and surfaced here when active.</p>
          </article>`);
      }
    } else if (al) {
      cards.push(unavailableCard('Active weather alerts', 'NWS',
        al.url, 'NWS alerts feed unavailable for this point.'));
    }

    // 4. U.S. Drought Monitor — current weekly classification
    const dr = ds.drought;
    if (dr && dr.available && dr.data) {
      const cls = dr.data.class;
      const tone = cls >= 2 ? 'warn' : (cls === -1 ? 'good' : '');
      const mapDate = dr.data.map_date ? ` (map ${dr.data.map_date})` : '';
      cards.push(`
        <article class="src-card" data-tone="${tone}">
          <header class="src-head">
            <h3>Drought status</h3>
            <a class="src-link" href="${escapeAttr(dr.url)}" target="_blank" rel="noopener">U.S. Drought Monitor ↗</a>
          </header>
          <p class="src-headline">${escapeHTML(dr.data.label || 'Unknown')}${escapeHTML(mapDate)}</p>
          <p class="src-sub muted small">${cls >= 2 ? 'Drought down-regulates Pythium pressure (no prolonged saturation tail).' : 'No drought-driven adjustment to pathogen scoring.'}</p>
        </article>`);
    } else if (dr) {
      cards.push(unavailableCard('Drought status', 'U.S. Drought Monitor',
        dr.url, 'USDM service unavailable or point outside coverage.'));
    }

    // 5. Black-cutworm biofix (ISU)
    const bcw = ds.bcw_biofix;
    if (bcw && bcw.available) {
      const flightDate = bcw.earliest_flight_iso ? parseLocalDate(bcw.earliest_flight_iso) : null;
      const flightLbl = flightDate ? flightDate.toLocaleDateString(undefined, { month: 'long', day: 'numeric', year: 'numeric' }) : '—';
      cards.push(`
        <article class="src-card">
          <header class="src-head">
            <h3>Black-cutworm biofix</h3>
            <a class="src-link" href="${escapeAttr(bcw.url)}" target="_blank" rel="noopener">ISU ICM ↗</a>
          </header>
          <p class="src-headline">First significant flight: ${escapeHTML(flightLbl)}</p>
          <p class="src-sub muted small">${bcw.counties_reported} Iowa ${bcw.counties_reported === 1 ? 'county' : 'counties'} reporting · earliest used as upper-Midwest seed for the GDD-since-flight model.</p>
          <p class="src-foot muted small">Replaces the default mid-April biofix in the cutworm pressure scoring.</p>
        </article>`);
    } else if (bcw) {
      cards.push(unavailableCard('Black-cutworm biofix', 'ISU ICM',
        bcw.url, 'ISU report not yet posted for this season — using default mid-April biofix.'));
    }

    // 4. Primary forecast attribution
    if (ds.primary_forecast) {
      cards.push(`
        <article class="src-card">
          <header class="src-head">
            <h3>Primary forecast</h3>
            <a class="src-link" href="${escapeAttr(ds.primary_forecast.url)}" target="_blank" rel="noopener">Open-Meteo ↗</a>
          </header>
          <p class="src-sub muted small">${escapeHTML(ds.primary_forecast.covers || '')}</p>
        </article>`);
    }

    root.innerHTML = cards.join('');
  }

  function unavailableCard(title, label, url, reason) {
    return `
      <article class="src-card src-card-unavail">
        <header class="src-head">
          <h3>${escapeHTML(title)}</h3>
          ${url ? `<a class="src-link" href="${escapeAttr(url)}" target="_blank" rel="noopener">${escapeHTML(label)} ↗</a>` : ''}
        </header>
        <p class="src-sub muted small">${escapeHTML(reason)}</p>
      </article>`;
  }

  function escapeAttr(s) { return String(s == null ? '' : s).replace(/"/g, '&quot;'); }

  function formatAlertExpires(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleString(undefined, {
      weekday: 'short', month: 'short', day: 'numeric',
      hour: 'numeric', minute: '2-digit',
    });
  }

  function renderDepth(depth, crop) {
    const panel = document.getElementById('depthPanel');
    const root = document.getElementById('depthContent');
    if (!depth || !panel || !root) return;
    panel.hidden = false;

    const min = depth.min_in;
    const max = depth.max_in;
    const rec = depth.recommended_in;
    const drivers = depth.drivers || {};
    const notes = (depth.notes || []).map((n) => `<li>${escapeHTML(n)}</li>`).join('');

    const recHtml = depth.deferred
      ? `<div class="depth-rec deferred"><span class="depth-label">Recommendation</span>
           <span class="depth-value">Defer planting</span></div>`
      : `<div class="depth-rec"><span class="depth-label">Recommended depth</span>
           <span class="depth-value">${rec != null ? rec.toFixed(2) + '"' : '—'}</span>
           <span class="depth-range muted small">${crop?.label || 'Crop'} window: ${min}"–${max}"</span></div>`;

    const driversHtml = `
      <dl class="depth-drivers">
        <div><dt>Avg soil temp (96h)</dt><dd>${drivers.avg_soil_temp_f != null ? drivers.avg_soil_temp_f.toFixed(0) + '°F' : '—'}</dd></div>
        <div><dt>Topsoil moisture</dt><dd>${drivers.avg_topsoil_moisture != null ? (drivers.avg_topsoil_moisture * 100).toFixed(0) + '%' : '—'}</dd></div>
        <div><dt>Subsoil moisture (3-9cm)</dt><dd>${drivers.avg_subsoil_moisture != null ? (drivers.avg_subsoil_moisture * 100).toFixed(0) + '%' : '—'}</dd></div>
        <div><dt>Rain next 24h</dt><dd>${drivers.rain_24h_in != null ? drivers.rain_24h_in.toFixed(2) + '"' : '—'}</dd></div>
        <div><dt>Rain next 7d</dt><dd>${drivers.rain_7d_in != null ? drivers.rain_7d_in.toFixed(2) + '"' : '—'}</dd></div>
      </dl>`;

    const notesHtml = notes
      ? `<div class="depth-notes"><h4>Why this depth</h4><ul>${notes}</ul></div>`
      : '<div class="depth-notes muted small">Conditions land in the standard depth window — no adjustment needed.</div>';

    root.innerHTML = recHtml + driversHtml + notesHtml;
  }

  function renderDaily(d) {
    if (!d || !d.time || !d.time.length) return '<p class="muted">No daily forecast available.</p>';
    return d.time.map((iso, i) => {
      const date = parseLocalDate(iso);
      const dow = date.toLocaleDateString(undefined, { weekday: 'short' });
      const dateLabel = date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
      const survival = d.survival_pct?.[i];
      const survivalLevel = survival == null ? '' : survival >= 85 ? 'low' : survival >= 60 ? 'moderate' : 'high';
      const survivalRow = survival == null
        ? '<div class="survival muted">survival —</div>'
        : `<div class="survival" data-level="${survivalLevel}">${survival}% survival</div>`;

      // High/low vs same-date prior-year normal (5 yr avg). Positive = warmer than typical.
      const normMax = d.normal_tmax_f?.[i];
      const normMin = d.normal_tmin_f?.[i];
      const tmaxV = d.tmax_f?.[i];
      const tminV = d.tmin_f?.[i];
      let vsNormal = '';
      if (normMax != null && normMin != null && tmaxV != null && tminV != null) {
        const meanForecast = (tmaxV + tminV) / 2;
        const meanNormal = (normMax + normMin) / 2;
        const delta = meanForecast - meanNormal;
        const sign = delta >= 0 ? '+' : '';
        const cls = Math.abs(delta) < 3 ? 'muted' : (delta > 0 ? 'warm' : 'cool');
        vsNormal = `<div class="vs-normal ${cls}">${sign}${delta.toFixed(0)}° vs normal</div>`;
      }

      const isClimate = !!(d.is_climate && d.is_climate[i]);
      const climateCls = isClimate ? ' is-climate' : '';
      const tempsTxt = (tmaxV != null && tminV != null)
        ? `${Math.round(tmaxV)}° / ${Math.round(tminV)}°`
        : '— / —';
      const precipTxt = d.precip_in?.[i] != null
        ? `${d.precip_in[i].toFixed(2)}" rain`
        : '— rain';
      const uvTxt = isClimate ? '' : `<div class="uv">UV ${(d.uv_max?.[i] ?? 0).toFixed(1)}</div>`;
      const climateBadge = isClimate
        ? '<div class="climate-badge" title="Prior-year climate average — not a live forecast">climate avg</div>'
        : '';

      return `
        <div class="day${climateCls}">
          <div class="dow">${dow}</div>
          <div class="date">${dateLabel}</div>
          ${climateBadge}
          <div class="temps">${tempsTxt}</div>
          <div class="precip">${precipTxt}</div>
          ${uvTxt}
          ${vsNormal}
          ${survivalRow}
        </div>`;
    }).join('');
  }

  function renderScmDetail(scm) {
    const season = scm.season || {};
    const peaks = season.peaks_gdd || [];
    const cur = season.gdd_today;
    const seasonLabel = `${cur} DD base ${season.gdd_base_f}°F since Jan 1 · ${season.generation_label || ''}`;

    const summary = [];
    if (season.dd_to_next_peak != null && season.next_peak_gdd != null) {
      const gen = ['1st', '2nd', '3rd'][peaks.indexOf(season.next_peak_gdd)] || '';
      summary.push(scmStat(
        `${season.dd_to_next_peak} DD`,
        `to next ${gen} fly peak (${season.next_peak_gdd} DD)`,
        ''
      ));
    } else {
      summary.push(scmStat('Past', 'all flagged adult-fly peaks', 'late-season pressure tapering'));
    }

    // Best/worst summaries use the forecast-grade window only (climate-projected
    // days past day 14 are too uncertain to call out as "best" or "worst").
    const horizonLabel = `next ${latest?.forecast_horizon_days || 14} days`;
    if (scm.best_day) {
      const d = parseLocalDate(scm.best_day);
      const best = scm.days.find(x => x.date === scm.best_day);
      summary.push(scmStat(
        `${best?.survival_pct ?? '—'}%`,
        `best survival, ${horizonLabel}`,
        d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' }),
        'good'
      ));
    }
    if (scm.worst_day && scm.worst_day !== scm.best_day) {
      const d = parseLocalDate(scm.worst_day);
      const worst = scm.days.find(x => x.date === scm.worst_day);
      summary.push(scmStat(
        `${worst?.survival_pct ?? '—'}%`,
        `lowest survival, ${horizonLabel}`,
        d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' }),
        'bad'
      ));
    }
    if (scm.organic_load) {
      summary.push(scmStat(
        '!',
        'manure / heavy residue is amplifying egg-laying',
        'consider an insecticide-treated seed',
        'warn'
      ));
    }

    const daysHtml = scm.days.map(scmDayCard).join('');

    const conf = season.confidence;
    const confNote = conf === 'low'
      ? ' · Low confidence — limited season history available'
      : conf === 'moderate' ? ' · Moderate confidence — partial archive coverage' : '';
    const foot =
      `Adult fly peaks at 354 / 1080 / 1800 DD base 39°F (Iowa State / NCERA).` +
      ` Survival projects only against seedcorn maggot — not all risks combined.${confNote}`;

    const hasExtended = scm.days.some((d) => d.is_climate);
    const toggleHtml = hasExtended
      ? `<div class="scm-extended-actions">
           <button type="button" class="btn ghost small scm-toggle-btn">Show 31 days</button>
           <span class="extended-disclaimer muted small" hidden>Less accurate after 14 days</span>
         </div>`
      : '';

    return `
      <p class="muted small scm-season-label">${escapeHTML(seasonLabel)}</p>
      <div class="scm-summary">${summary.join('')}</div>
      <div class="scm-days">${daysHtml}</div>
      ${toggleHtml}
      <p class="muted small scm-foot">${escapeHTML(foot)}</p>
    `;
  }

  function scmDayCard(d) {
    const date = parseLocalDate(d.date);
    const dow = date.toLocaleDateString(undefined, { weekday: 'short' });
    const dl  = date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
    // Tighten the long activity label so it fits on one line in a compact card.
    const flyShort = (d.fly_activity || '').replace(/\s*fly activity$/i, '').trim() || '—';
    const phaseShort = compactPhase(d.phase);
    const climateCls = d.is_climate ? ' is-climate' : '';
    const climateBadge = d.is_climate
      ? '<span class="climate-badge" title="Projected from prior-year climate normals — not from a live forecast">climate avg</span>'
      : '';
    const soil = d.avg_soil_f != null ? `${d.avg_soil_f.toFixed(0)}°F` : '—';
    return `
      <div class="scm-day${climateCls}" data-level="${d.level}">
        <div class="scm-day-head">
          <div class="scm-day-when">
            <div class="dow">${dow}</div>
            <div class="date">${dl}</div>
            ${climateBadge}
          </div>
          <div class="scm-day-survival">
            <div class="scm-survival-pct">${d.survival_pct}%</div>
            <div class="scm-survival-label">survival</div>
          </div>
        </div>
        <div class="scm-meter" title="Survival probability vs. seedcorn maggot only">
          <div class="scm-meter-fill" style="width:${d.survival_pct}%"></div>
        </div>
        <ul class="scm-day-stats">
          <li title="Adult fly activity inferred from GDD distance to nearest generation peak">
            <span class="scm-stat-key">Flies</span>
            <span class="scm-stat-val">${escapeHTML(flyShort)}</span>
          </li>
          <li title="${escapeHTML(d.phase || '')}">
            <span class="scm-stat-key">Phase</span>
            <span class="scm-stat-val">${escapeHTML(phaseShort)}</span>
          </li>
          <li title="Estimated days from planting to seedling emergence at this soil temperature">
            <span class="scm-stat-key">Germ</span>
            <span class="scm-stat-val">${d.germination_days}d</span>
          </li>
          <li title="Average soil temp (6cm) over the 96h post-planting window">
            <span class="scm-stat-key">Soil</span>
            <span class="scm-stat-val">${soil}</span>
          </li>
        </ul>
      </div>`;
  }

  function scmStat(value, label, sub, tone) {
    const cls = tone ? ` scm-stat-${tone}` : '';
    return `
      <div class="scm-stat${cls}">
        <div class="scm-stat-value">${escapeHTML(String(value))}</div>
        <div class="scm-stat-label">${escapeHTML(label)}</div>
        ${sub ? `<div class="scm-stat-sub muted">${escapeHTML(sub)}</div>` : ''}
      </div>`;
  }

  function renderHistory(history, climatology, daily) {
    const panel = document.getElementById('historyPanel');
    const content = document.getElementById('historyContent');
    if (!history || history.cumulative_precip_in == null) {
      panel.hidden = true;
      return;
    }

    // Antecedent stats — last ~30 days from the Archive API.
    const tiles = [];
    tiles.push(stat(
      `${history.cumulative_precip_in.toFixed(2)}"`,
      `Last ${history.days}d rainfall`,
      `${history.wet_days} wet day${history.wet_days === 1 ? '' : 's'}`
    ));
    if (history.avg_soil_f != null) {
      const trendLabel = history.soil_temp_trend_f == null
        ? ''
        : (history.soil_temp_trend_f >= 0.5 ? `↑ ${history.soil_temp_trend_f.toFixed(1)}°F warming`
          : history.soil_temp_trend_f <= -0.5 ? `↓ ${Math.abs(history.soil_temp_trend_f).toFixed(1)}°F cooling`
          : 'Steady');
      tiles.push(stat(`${history.avg_soil_f.toFixed(0)}°F`, `Avg subsoil temp`, trendLabel));
    }
    if (history.frost_days > 0) {
      tiles.push(stat(`${history.frost_days}`, `Frost days in last ${history.days}d`, ''));
    }

    // Climatology — same-week-of-year averaged across prior years.
    if (climatology && climatology.years_sampled > 0) {
      const days = climatology.days || [];
      const validHi = days.map(d => d.normal_tmax_f).filter(x => x != null);
      const validLo = days.map(d => d.normal_tmin_f).filter(x => x != null);
      if (validHi.length && validLo.length) {
        const avgHi = validHi.reduce((a, b) => a + b, 0) / validHi.length;
        const avgLo = validLo.reduce((a, b) => a + b, 0) / validLo.length;
        const fcastHi = (daily?.tmax_f || []).reduce((a, b) => a + b, 0) / Math.max(1, daily.tmax_f.length);
        const fcastLo = (daily?.tmin_f || []).reduce((a, b) => a + b, 0) / Math.max(1, daily.tmin_f.length);
        const dHi = fcastHi - avgHi;
        const dLo = fcastLo - avgLo;
        const summary = `Forecast week: ${fcastHi.toFixed(0)}° / ${fcastLo.toFixed(0)}°`;
        const dHiSign = dHi >= 0 ? '+' : '';
        const dLoSign = dLo >= 0 ? '+' : '';
        tiles.push(stat(
          `${avgHi.toFixed(0)}° / ${avgLo.toFixed(0)}°`,
          `Typical for this week (${climatology.years_sampled}-yr avg)`,
          `${summary} · ${dHiSign}${dHi.toFixed(0)}° / ${dLoSign}${dLo.toFixed(0)}°`
        ));
      }
      if (climatology.frost_prob_window != null) {
        const pct = Math.round(climatology.frost_prob_window * 100);
        tiles.push(stat(
          `${pct}%`,
          `Historical frost probability`,
          `Avg chance any night below 32°F over the next ${days.length} days`
        ));
      }
    }

    content.innerHTML = tiles.join('');
    panel.hidden = false;
  }

  function stat(value, label, sub) {
    return `
      <div class="hist-tile">
        <div class="hist-value">${value}</div>
        <div class="hist-label">${escapeHTML(label)}</div>
        ${sub ? `<div class="hist-sub muted">${escapeHTML(sub)}</div>` : ''}
      </div>`;
  }

  function drawChart(h) {
    if (typeof Chart === 'undefined') {
      // Chart.js still loading — wait for it.
      return setTimeout(() => drawChart(h), 80);
    }
    const ctx = document.getElementById('hourlyChart').getContext('2d');
    const labels = h.time.map((iso) => {
      const d = new Date(iso);
      return d.toLocaleTimeString([], { weekday: 'short', hour: 'numeric' });
    });
    const css = getComputedStyle(document.documentElement);
    const colorAir = css.getPropertyValue('--accent').trim() || '#c47a2c';
    const colorSoil = css.getPropertyValue('--brand').trim() || '#3f6b3a';
    const colorRain = css.getPropertyValue('--sky').trim() || '#4f7da7';
    const ink = css.getPropertyValue('--ink-2').trim() || '#4a5142';
    const grid = css.getPropertyValue('--line').trim() || '#e3dfd2';

    if (chartInstance) chartInstance.destroy();
    chartInstance = new Chart(ctx, {
      type: 'line',
      data: {
        labels,
        datasets: [
          { label: 'Air °F',  data: h.air_temp_f,  borderColor: colorAir,  backgroundColor: 'transparent', tension: 0.3, yAxisID: 'y' },
          { label: 'Soil °F', data: h.soil_temp_f, borderColor: colorSoil, backgroundColor: 'transparent', tension: 0.3, yAxisID: 'y' },
          { label: 'Rain in', data: h.precip_in,   type: 'bar', backgroundColor: colorRain + '88', borderColor: colorRain, yAxisID: 'y1' },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        scales: {
          x: { ticks: { color: ink, maxTicksLimit: 8 }, grid: { color: grid } },
          y:  { position: 'left',  ticks: { color: ink }, grid: { color: grid }, title: { display: true, text: '°F', color: ink } },
          y1: { position: 'right', ticks: { color: ink }, grid: { drawOnChartArea: false }, title: { display: true, text: 'inches', color: ink } },
        },
        plugins: {
          legend: { labels: { color: ink, usePointStyle: true } },
        },
      },
    });
  }

  function compactPhase(phase) {
    if (!phase) return '—';
    // Drop "fly" and the leading tilde so the label fits in a narrow card.
    return phase.replace(/\bfly\s+/i, '').replace(/^~/, '');
  }

  function setupExtendedToggles(data) {
    const horizon = data.forecast_horizon_days || 14;
    const heading = document.getElementById('dailyHeading');
    if (heading) heading.textContent = `${horizon}-day outlook`;

    const sections = [
      { panelId: 'plantPanel', items: data.plant_days || [] },
      { panelId: 'dailyPanel', items: (data.daily && data.daily.is_climate) || [] },
    ];
    const hasExtended = (items) => Array.isArray(items)
      && items.some((x) => x === true || (x && x.is_climate === true));

    sections.forEach((s) => {
      const panel = document.getElementById(s.panelId);
      if (!panel) return;
      const btn = panel.querySelector('.toggle-extended');
      const disclaim = panel.querySelector('.extended-disclaimer');
      if (!btn) return;
      if (!hasExtended(s.items)) {
        btn.hidden = true;
        if (disclaim) disclaim.hidden = true;
        panel.classList.remove('extended');
        return;
      }
      // Reset to collapsed state on each render so a refresh doesn't carry
      // stale extended-state forward into a freshly-loaded report.
      panel.classList.remove('extended');
      btn.hidden = false;
      btn.textContent = 'Show 31 days';
      if (disclaim) disclaim.hidden = true;
      btn.onclick = () => {
        const isOpen = panel.classList.toggle('extended');
        btn.textContent = isOpen ? 'Show 14 days' : 'Show 31 days';
        if (disclaim) disclaim.hidden = !isOpen;
      };
    });
  }

  function escapeHTML(s) { return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
})();
