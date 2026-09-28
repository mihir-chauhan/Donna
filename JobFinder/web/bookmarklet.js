/*
 * JobFinder browser importer.
 *
 * Runs inside a job board you are already signed into, reads the job cards out
 * of the live DOM, and POSTs them to the local JobFinder server. This is the
 * dependable way to get LinkedIn / Handshake / Indeed listings in, because the
 * page has already done the authentication and JavaScript rendering for you.
 *
 * Install: make a bookmark whose URL is
 *   javascript:(function(){var s=document.createElement('script');s.src='http://127.0.0.1:8080/bookmarklet.js?'+Date.now();document.body.appendChild(s);})()
 * then open a job search page and click it.
 */
(function () {
  'use strict';

  const SERVER = 'http://127.0.0.1:8080';

  const text = (root, selector) => {
    const el = root.querySelector(selector);
    return el ? el.textContent.replace(/\s+/g, ' ').trim() : '';
  };
  const attr = (root, selector, name) => {
    const el = root.querySelector(selector);
    return el ? (el.getAttribute(name) || '') : '';
  };
  const absolute = (href) => {
    if (!href) return '';
    try { return new URL(href, location.origin).href.split('?')[0]; } catch (_) { return href; }
  };

  function scrapeLinkedIn() {
    const cards = document.querySelectorAll('[data-job-id], .base-card[data-entity-urn]');
    return Array.from(cards).map((card) => {
      const urn = card.getAttribute('data-entity-urn') || '';
      return {
        source: 'linkedin',
        external_id: card.getAttribute('data-job-id') || urn.split(':').pop() || '',
        title: text(card, '.job-card-list__title--link, .job-card-list__title, .base-search-card__title, a[class*="title"] strong') ||
               attr(card, 'a[class*="title"]', 'aria-label'),
        company: text(card, '.artdeco-entity-lockup__subtitle, .job-card-container__primary-description, .base-search-card__subtitle'),
        location: text(card, '.job-card-container__metadata-item, .artdeco-entity-lockup__caption, .job-search-card__location'),
        url: absolute(attr(card, 'a[href*="/jobs/view/"]', 'href')),
        salary: text(card, '.job-card-container__metadata-wrapper .tvm__text, .job-search-card__salary-info'),
        posted_at: attr(card, 'time', 'datetime'),
      };
    });
  }

  function scrapeHandshake() {
    const cards = document.querySelectorAll('[data-hook="jobs-card"], [class*="JobCard"], a[href*="/job-search/"], a[href*="/jobs/"]');
    const seen = new Set();
    const jobs = [];
    cards.forEach((node) => {
      const card = node.closest('[data-hook="jobs-card"], li, article, div[class*="Card"]') || node;
      const href = absolute(node.getAttribute('href') || attr(card, 'a[href*="/job"]', 'href'));
      const id = (href.match(/\/(?:job-search|jobs)\/(\d+)/) || [])[1] || href;
      if (!id || seen.has(id)) return;
      seen.add(id);

      const title = text(card, '[data-hook="job-title"], h1, h2, h3, [class*="title"]');
      if (!title) return;
      jobs.push({
        source: 'handshake',
        external_id: String(id),
        title: title,
        company: text(card, '[data-hook="employer-name"], [class*="employer"], [class*="Employer"]'),
        location: text(card, '[data-hook="job-location"], [class*="location"], [class*="Location"]'),
        url: href,
        employment_type: text(card, '[class*="employmentType"], [class*="job-type"]'),
      });
    });
    return jobs;
  }

  function scrapeIndeed() {
    const cards = document.querySelectorAll('.job_seen_beacon, [data-jk], .cardOutline');
    return Array.from(cards).map((card) => {
      const jk = card.getAttribute('data-jk') ||
                 (attr(card, 'a[data-jk]', 'data-jk')) ||
                 ((attr(card, 'a[href*="jk="]', 'href').match(/jk=([0-9a-f]+)/) || [])[1] || '');
      return {
        source: 'indeed',
        external_id: jk,
        title: attr(card, 'h2.jobTitle span[title]', 'title') || text(card, 'h2.jobTitle'),
        company: text(card, '[data-testid="company-name"], .companyName'),
        location: text(card, '[data-testid="text-location"], .companyLocation'),
        url: jk ? 'https://www.indeed.com/viewjob?jk=' + jk : absolute(attr(card, 'a', 'href')),
        salary: text(card, '[data-testid="attribute_snippet_testid"], .salary-snippet-container'),
        posted_at: text(card, '[data-testid="myJobsStateDate"], .date'),
      };
    });
  }

  // Any page that publishes schema.org JobPosting data.
  function scrape() {
    const host = location.hostname;
    if (host.includes('linkedin.com')) return scrapeLinkedIn();
    if (host.includes('joinhandshake.com')) return scrapeHandshake();
    if (host.includes('indeed.com')) return scrapeIndeed();
    return null;
  }

  function toast(message, isError) {
    const box = document.createElement('div');
    box.textContent = message;
    box.style.cssText =
      'position:fixed;z-index:2147483647;right:18px;bottom:18px;max-width:340px;padding:12px 16px;' +
      'border-radius:10px;font:14px -apple-system,system-ui,sans-serif;color:#fff;box-shadow:0 6px 24px rgba(0,0,0,.28);' +
      'background:' + (isError ? '#b3261e' : '#1f6f43');
    document.body.appendChild(box);
    setTimeout(() => box.remove(), 6000);
  }

  // The server only accepts imports from these boards' pages (see README).
  const scraped = scrape();
  if (!scraped) {
    toast('JobFinder: the importer works on LinkedIn, Handshake and Indeed search pages only.', true);
    return;
  }
  const jobs = scraped.filter((j) => j && j.title);
  if (!jobs.length) {
    toast('JobFinder: no job cards found on this page. Scroll the results list and try again.', true);
    return;
  }

  fetch(SERVER + '/api/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ source: '', jobs: jobs }),
  })
    .then((r) => r.json().then((body) => {
      if (!r.ok) throw new Error(body.error || 'HTTP ' + r.status);
      return body;
    }))
    .then((result) => {
      toast(`JobFinder: ${result.inserted} new, ${result.updated} updated (${jobs.length} on page).`, false);
    })
    .catch((err) => {
      toast('JobFinder: could not reach the server at ' + SERVER + ' — is it running? ' + err.message, true);
    });
})();
