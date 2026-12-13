document.addEventListener('DOMContentLoaded', function () {
    const root = document.getElementById('weekly-timetable');
    const dataEl = document.getElementById('wt-events-data');
    if (!root || !dataEl) return;

    let eventsMap = {};
    try {
        eventsMap = JSON.parse(dataEl.textContent || '{}');
    } catch (e) {
        return;
    }

    const weekButtons = Array.from(root.querySelectorAll('[data-wt-week]'));
    const weekPanels = Array.from(root.querySelectorAll('[data-wt-week-panel]'));
    const filterButtons = Array.from(root.querySelectorAll('[data-wt-filter]'));
    const detailPanel = document.getElementById('wt-detail-panel');

    let activeFilter = 'all';
    let selectedEventId = null;
    const initialSelected = root.querySelector('.wt-ev-btn.is-selected');
    if (initialSelected) {
        selectedEventId = initialSelected.dataset.wtEventId;
    }

    function getActivePanel() {
        return weekPanels.find(function (p) { return !p.hidden; }) || weekPanels[0];
    }

    function renderDetail(eventId) {
        selectedEventId = eventId ? String(eventId) : null;
        root.querySelectorAll('.wt-ev-btn').forEach(function (btn) {
            const isSelected = selectedEventId !== null && btn.dataset.wtEventId === selectedEventId;
            btn.classList.toggle('is-selected', isSelected);
            btn.setAttribute('aria-pressed', String(isSelected));
        });

        if (!detailPanel) return;
        const ev = selectedEventId ? eventsMap[selectedEventId] : null;
        if (!ev) {
            detailPanel.hidden = true;
            return;
        }
        detailPanel.hidden = false;

        const dateEl = detailPanel.querySelector('[data-wt-detail-date]');
        const titleEl = detailPanel.querySelector('[data-wt-detail-title]');
        const descEl = detailPanel.querySelector('[data-wt-detail-desc]');
        const ltHeadEl = detailPanel.querySelector('[data-wt-detail-lt-head]');
        const ltListEl = detailPanel.querySelector('[data-wt-detail-lt-list]');
        const gcalEl = detailPanel.querySelector('[data-wt-detail-gcal]');
        const commEl = detailPanel.querySelector('[data-wt-detail-community]');

        if (dateEl) dateEl.textContent = ev.date_label + ' ' + ev.time_label + ' (JST)';
        if (titleEl) titleEl.textContent = ev.community_name;
        if (descEl) descEl.textContent = ev.description || '集会の詳細は集会ページでご確認ください。';
        if (ltHeadEl) {
            ltHeadEl.textContent = ev.has_lt
                ? '予定されている発表（' + ev.lt_count + '件）'
                : '発表予定';
        }
        if (ltListEl) {
            ltListEl.textContent = '';
            if (!ev.details || ev.details.length === 0) {
                const li = document.createElement('li');
                li.className = 'wt-lt-item text-muted';
                li.textContent = '通常の交流・雑談回（発表登録なし）';
                ltListEl.appendChild(li);
            } else {
                ev.details.forEach(function (d) {
                    const li = document.createElement('li');
                    li.className = 'wt-lt-item';
                    const strong = document.createElement('strong');
                    strong.className = 'text-primary';
                    strong.textContent = d.time_label;
                    const titleSpan = document.createElement('span');
                    titleSpan.className = 'fw-bold ms-1';
                    titleSpan.textContent = d.title;
                    li.appendChild(strong);
                    li.appendChild(titleSpan);
                    if (d.speaker) {
                        const sp = document.createElement('span');
                        sp.className = 'text-muted ms-1';
                        sp.textContent = '(' + d.speaker + 'さん)';
                        li.appendChild(sp);
                    }
                    ltListEl.appendChild(li);
                });
            }
        }
        if (gcalEl) {
            if (ev.google_calendar_url) {
                gcalEl.href = ev.google_calendar_url;
                gcalEl.rel = 'noopener noreferrer';
                gcalEl.target = '_blank';
                gcalEl.hidden = false;
            } else {
                gcalEl.hidden = true;
            }
        }
        if (commEl && ev.community_url) {
            commEl.href = ev.community_url;
        }
    }

    function ensureVisibleSelection(panel) {
        if (!panel) {
            renderDetail(null);
            return;
        }
        const isMobile = window.innerWidth < 992;
        const visibleBtns = Array.from(panel.querySelectorAll('.wt-ev-btn')).filter(function (btn) {
            if (btn.hidden || btn.closest('[data-wt-band-row]')?.hidden) return false;
            if (isMobile && btn.closest('.wt-cell')?.classList.contains('is-mob-hidden')) return false;
            return true;
        });
        const stillVisible = visibleBtns.some(function (b) { return b.dataset.wtEventId === selectedEventId; });
        if (!stillVisible) {
            renderDetail(visibleBtns.length ? visibleBtns[0].dataset.wtEventId : null);
        }
    }

    function applyFilter() {
        weekPanels.forEach(function (panel) {
            const ltOnly = activeFilter === 'lt';
            panel.querySelectorAll('.wt-ev-btn').forEach(function (btn) {
                btn.hidden = ltOnly && btn.dataset.wtHasLt !== 'true';
            });
            panel.querySelectorAll('[data-wt-band-row]').forEach(function (el) {
                el.hidden = ltOnly && el.dataset.wtBandHasLt !== 'true';
            });
            panel.querySelectorAll('.wt-cell').forEach(function (cell) {
                const hasVisible = Array.from(cell.querySelectorAll('.wt-ev-btn')).some(function (b) { return !b.hidden; });
                cell.classList.toggle('is-empty', !hasVisible);
            });
            const emptyBanner = panel.querySelector('[data-wt-filter-empty]');
            if (emptyBanner) {
                const anyVisible = Array.from(panel.querySelectorAll('.wt-ev-btn')).some(function (b) { return !b.hidden; });
                emptyBanner.hidden = anyVisible;
            }
        });
        ensureVisibleSelection(getActivePanel());
    }

    weekButtons.forEach(function (button) {
        button.addEventListener('click', function () {
            const targetId = button.dataset.wtWeek;
            weekButtons.forEach(function (tab) {
                const active = tab === button;
                tab.classList.toggle('is-active', active);
                tab.setAttribute('aria-pressed', String(active));
            });
            weekPanels.forEach(function (panel) {
                panel.hidden = panel.id !== targetId;
            });
            ensureVisibleSelection(getActivePanel());
        });
    });

    filterButtons.forEach(function (button) {
        button.addEventListener('click', function () {
            activeFilter = button.dataset.wtFilter;
            filterButtons.forEach(function (btn) {
                const active = btn === button;
                btn.classList.toggle('is-active', active);
                btn.setAttribute('aria-pressed', String(active));
            });
            applyFilter();
        });
    });

    weekPanels.forEach(function (panel) {
        const mobTabs = Array.from(panel.querySelectorAll('[data-wt-mob-day]'));
        mobTabs.forEach(function (tab) {
            tab.addEventListener('click', function () {
                const dayIso = tab.dataset.wtMobDay;
                mobTabs.forEach(function (t) {
                    const active = t === tab;
                    t.classList.toggle('is-active', active);
                    t.setAttribute('aria-pressed', String(active));
                });
                panel.querySelectorAll('[data-wt-day-col]').forEach(function (col) {
                    col.classList.toggle('is-mob-hidden', col.dataset.wtDayCol !== dayIso);
                });
                ensureVisibleSelection(panel);
            });
        });
    });

    root.addEventListener('click', function (event) {
        const btn = event.target.closest('.wt-ev-btn');
        if (!btn) return;
        renderDetail(btn.dataset.wtEventId);
        if (window.innerWidth < 992 && detailPanel && !detailPanel.hidden) {
            detailPanel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
    });
});
