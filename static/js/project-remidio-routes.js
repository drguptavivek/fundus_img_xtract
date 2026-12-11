/*
 * Project summary: Remidio API routing panel.
 * The server renders one row per route with its own figures in data attributes.
 * This script applies the Active/All filter and derives each profile's header
 * totals from the route rows the current filter shows.
 */
(function () {
  'use strict';

  var numberFormat = new Intl.NumberFormat('en-US');

  function isActiveRow(row) {
    return row.dataset.remidioRouteActive === 'true';
  }

  function summarize(rows) {
    return rows.reduce(function (totals, row) {
      var lastExam = row.dataset.remidioRouteLastExam || '';
      totals.routes += 1;
      totals.routed += parseInt(row.dataset.remidioRouteRouted, 10) || 0;
      totals.recent += parseInt(row.dataset.remidioRouteRecent, 10) || 0;
      if (lastExam > totals.last) {
        totals.last = lastExam; // ISO YYYY-MM-DD strings compare chronologically
      }
      return totals;
    }, { routes: 0, routed: 0, recent: 0, last: '' });
  }

  function setTotal(profile, key, value) {
    var target = profile.querySelector('[data-remidio-profile-total="' + key + '"]');
    if (target) {
      target.textContent = value;
    }
  }

  function apply(section) {
    var activeOnly = section.dataset.remidioRouteFilter === 'active';
    var shownProfiles = 0;
    section.querySelectorAll('[data-remidio-route-profile]').forEach(function (profile) {
      var rows = Array.prototype.slice.call(profile.querySelectorAll('tr[data-remidio-route-active]'));
      var visibleRows = activeOnly ? rows.filter(isActiveRow) : rows;
      var profileActive = profile.dataset.remidioProfileActive === 'true';
      var show = !activeOnly || (profileActive && visibleRows.length > 0);
      profile.hidden = !show;
      if (!show) {
        return;
      }
      shownProfiles += 1;
      var totals = summarize(visibleRows);
      setTotal(profile, 'routes', numberFormat.format(totals.routes));
      setTotal(profile, 'routed', numberFormat.format(totals.routed));
      setTotal(profile, 'recent', numberFormat.format(totals.recent));
      setTotal(profile, 'last', totals.last || '—');
    });
    var count = section.querySelector('[data-remidio-route-profile-count]');
    if (count) {
      count.textContent = shownProfiles + (activeOnly ? ' active' : '') + ' profile' + (shownProfiles === 1 ? '' : 's');
    }
    var empty = section.querySelector('[data-remidio-route-empty]');
    if (empty) {
      empty.hidden = !(activeOnly && shownProfiles === 0);
    }
  }

  function init() {
    document.querySelectorAll('[data-remidio-route-filter]').forEach(apply);
  }

  document.addEventListener('change', function (event) {
    var input = event.target.closest('[data-remidio-route-filter-input]');
    if (!input) {
      return;
    }
    var section = input.closest('[data-remidio-route-filter]');
    if (section) {
      section.dataset.remidioRouteFilter = input.value;
      apply(section);
    }
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
}());
