// Signed-in state and library selection. Loads before app-sqlite.js, which
// asks getLibrary() which database file to open. Without the account API
// (a static deploy) everything falls back to ./gamecache.sqlite.gz.
(() => {
  const LIBRARY_KEY = 'playchestLibrary';
  const SITE_LIBRARY = { id: 'site', name: 'Shared library', kind: 'site', url: './gamecache.sqlite.gz', available: true };

  const state = { me: null, apiAvailable: false, library: null };

  function storageGet(key) {
    try { return localStorage.getItem(key); } catch (error) { return null; }
  }

  function storageSet(key, value) {
    try {
      if (value === null) localStorage.removeItem(key);
      else localStorage.setItem(key, value);
    } catch (error) { /* private mode */ }
  }

  async function api(path, options = {}) {
    const init = { credentials: 'same-origin', cache: 'no-store', ...options, headers: { ...(options.headers || {}) } };
    if (options.body !== undefined && typeof options.body !== 'string') {
      init.body = JSON.stringify(options.body);
    }
    if (init.method && init.method !== 'GET' && init.method !== 'HEAD') {
      init.headers['Content-Type'] = 'application/json';
      if (init.body === undefined) init.body = '{}';
    }
    const response = await fetch(path, init);
    let payload = null;
    try { payload = await response.json(); } catch (error) { payload = null; }
    if (!response.ok) {
      const error = new Error(payload?.error || `Request failed (${response.status})`);
      error.status = response.status;
      throw error;
    }
    return payload;
  }

  async function loadMe() {
    try {
      const response = await fetch('/api/me', { credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok || !(response.headers.get('Content-Type') || '').includes('application/json')) {
        return null;
      }
      state.apiAvailable = true;
      return await response.json();
    } catch (error) {
      return null;
    }
  }

  function libraryUrl(entry) {
    if (entry.kind === 'collection') return '/api/library/me.sqlite.gz';
    if (entry.kind === 'group') return `/api/library/groups/${entry.groupId}.sqlite.gz`;
    return SITE_LIBRARY.url;
  }

  function libraryOptions() {
    const me = state.me;
    if (!me) return [SITE_LIBRARY];
    const options = (me.libraries || []).map(entry => ({ ...entry, url: libraryUrl(entry) }));
    if (me.instanceLibrary) options.push(SITE_LIBRARY);
    return options;
  }

  function chooseLibrary() {
    if (!state.apiAvailable) return SITE_LIBRARY;
    const me = state.me;
    if (!me?.user) return me?.instanceLibrary ? SITE_LIBRARY : null;

    const options = libraryOptions();
    const urlChoice = new URLSearchParams(location.search).get('library');
    const wanted = urlChoice || storageGet(LIBRARY_KEY);
    const pick = options.find(option => option.id === wanted && option.available)
      || options.find(option => option.available);
    return pick || null;
  }

  function setLibrary(id) {
    storageSet(LIBRARY_KEY, id);
    const url = new URL(location.href);
    url.searchParams.delete('library');
    location.href = url.toString();
  }

  // ------------------------------------------------------------ rendering

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    Object.entries(attrs).forEach(([key, value]) => {
      if (value === null || value === undefined || value === false) return;
      if (key === 'class') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? '' : value);
    });
    children.flat().forEach(child => {
      if (child === null || child === undefined || child === false) return;
      node.append(child.nodeType ? child : document.createTextNode(String(child)));
    });
    return node;
  }

  function icon(name, extra = '') {
    return el('span', { class: `material-symbols-rounded ${extra}`.trim(), 'aria-hidden': 'true', text: name });
  }

  function initials(name) {
    return (name || '?').trim().split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase() || '?';
  }

  function renderAccountButton() {
    const slot = document.getElementById('accountSlot');
    if (!slot || !state.apiAvailable) return;
    const user = state.me?.user;
    const button = user
      ? el('a', { class: 'accountBtn', href: 'account.html', title: `${user.displayName} · Account and groups`,
        'aria-label': 'Account and groups' }, el('span', { class: 'avatar', text: initials(user.displayName) }))
      : el('a', { class: 'accountBtn accountBtnSignIn', href: 'account.html', title: 'Sign in or create an account' },
        icon('account_circle', 'icon-medium'), el('span', { class: 'accountBtnLabel', text: 'Sign in' }));
    slot.replaceChildren(button);
    slot.hidden = false;
  }

  function closePicker(menu, trigger) {
    menu.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
  }

  function renderLibraryPicker() {
    const title = document.querySelector('.pageTitle');
    if (!title || !state.library) return;
    const options = libraryOptions().filter(option => option.available || option.kind !== 'site');
    const signedIn = Boolean(state.me?.user);
    if (!signedIn) return;

    const trigger = el('button', {
      type: 'button', class: 'libraryPicker', 'aria-haspopup': 'menu', 'aria-expanded': 'false',
      title: 'Switch library',
    }, el('span', { class: 'libraryPickerName', text: state.library.name }), icon('expand_more', 'icon-small'));

    const menu = el('div', { class: 'libraryMenu', role: 'menu', hidden: true });
    const section = (label, items) => {
      if (!items.length) return;
      menu.append(el('div', { class: 'libraryMenuLabel', text: label }));
      items.forEach(option => {
        const active = option.id === state.library.id;
        menu.append(el('button', {
          type: 'button', role: 'menuitemradio', 'aria-checked': String(active),
          class: `libraryMenuItem${active ? ' is-active' : ''}`, disabled: !option.available,
          onclick: () => { if (!active) setLibrary(option.id); },
        },
        icon(option.kind === 'group' ? 'groups' : option.kind === 'site' ? 'public' : 'person', 'icon-small'),
        el('span', { class: 'libraryMenuName', text: option.name }),
        el('span', { class: 'libraryMenuMeta', text: option.available
          ? `${(option.gameCount || 0).toLocaleString()} games` : 'Preparing…' }),
        active ? icon('check', 'icon-small libraryMenuCheck') : null));
      });
    };
    section('You', options.filter(option => option.kind === 'collection'));
    section('Groups', options.filter(option => option.kind === 'group'));
    section('This server', options.filter(option => option.kind === 'site'));
    menu.append(el('a', { class: 'libraryMenuItem libraryMenuManage', href: 'account.html#groups', role: 'menuitem' },
      icon('group_add', 'icon-small'), el('span', { class: 'libraryMenuName', text: 'Create or join a group' })));

    trigger.addEventListener('click', event => {
      event.stopPropagation();
      const open = menu.hidden;
      menu.hidden = !open;
      trigger.setAttribute('aria-expanded', String(open));
      if (open) menu.querySelector('.libraryMenuItem:not([disabled])')?.focus();
    });
    document.addEventListener('click', event => {
      if (!menu.hidden && !menu.contains(event.target)) closePicker(menu, trigger);
    });
    menu.addEventListener('keydown', event => {
      const items = [...menu.querySelectorAll('.libraryMenuItem:not([disabled])')];
      const index = items.indexOf(document.activeElement);
      if (event.key === 'Escape') {
        event.stopPropagation();
        closePicker(menu, trigger);
        trigger.focus();
      } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        const next = items[(index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length];
        next?.focus();
      }
    });

    const wrap = el('div', { class: 'libraryPickerWrap' }, trigger, menu);
    title.replaceChildren(wrap);
    document.title = `${state.library.name} · PlayChest`;
  }

  // ----------------------------------------------------------- onboarding

  function onboardingShell(...children) {
    return el('section', { class: 'onboarding', 'aria-live': 'polite' }, ...children);
  }

  function welcomePanel() {
    const signupsEnabled = state.me?.signupsEnabled !== false;
    return onboardingShell(
      el('div', { class: 'onboardingArt', 'aria-hidden': 'true' }, el('span', { class: 'logo logoLarge' })),
      el('h2', { text: 'Every board game your group owns, in one place' }),
      el('p', { text: 'Link your BoardGameGeek collection, invite your friends, and pick tonight\'s game from everything the group has on its shelves.' }),
      el('div', { class: 'onboardingActions' },
        signupsEnabled ? el('a', { class: 'primary-btn', href: 'account.html?mode=register' }, 'Create an account') : null,
        el('a', { class: signupsEnabled ? 'secondary-btn' : 'primary-btn', href: 'account.html' }, 'Sign in')),
      el('ul', { class: 'onboardingSteps' },
        el('li', {}, icon('link', 'icon-small'), 'Add your BoardGameGeek username'),
        el('li', {}, icon('groups', 'icon-small'), 'Create a group and share the invite link'),
        el('li', {}, icon('casino', 'icon-small'), 'Browse and filter the combined collection')));
  }

  function linkPanel() {
    const input = el('input', {
      type: 'text', id: 'onboardingBgg', name: 'bggUsername', autocomplete: 'username', required: true,
      placeholder: 'Your BoardGameGeek username', maxlength: '50', 'aria-label': 'BoardGameGeek username',
    });
    const error = el('p', { class: 'formError', role: 'alert', hidden: true });
    const submit = el('button', { type: 'submit', class: 'primary-btn' }, 'Import my games');
    const form = el('form', { class: 'onboardingForm', onsubmit: async event => {
      event.preventDefault();
      submit.disabled = true;
      error.hidden = true;
      try {
        state.me = await api('/api/me/bgg', { method: 'PUT', body: { username: input.value } });
        showBlocked();
      } catch (failure) {
        error.textContent = failure.message;
        error.hidden = false;
        submit.disabled = false;
      }
    } }, input, submit);
    const groups = state.me?.groups || [];
    return onboardingShell(
      el('h2', { text: `Welcome, ${state.me.user.displayName}` }),
      el('p', { text: 'Which BoardGameGeek account holds your collection? We import the games you mark as owned. Your BGG collection needs to be public.' }),
      form, error,
      groups.length ? el('p', { class: 'onboardingHint', text: 'Your groups will appear here as soon as a member\'s collection finishes importing.' })
        : el('p', { class: 'onboardingHint' }, 'No BGG account? You can still ', el('a', { href: 'account.html#groups' }, 'join a group'), ' and browse its games.'));
  }

  function syncingPanel(collection) {
    return onboardingShell(
      el('div', { class: 'onboardingArt', 'aria-hidden': 'true' }, el('span', { class: 'loadingSpinner loadingSpinnerLarge' })),
      el('h2', { text: 'Importing your collection' }),
      el('p', {}, 'Fetching ', el('strong', { text: collection.username }), '\'s games from BoardGameGeek. Big collections can take a few minutes, and this page opens your library by itself when it is ready.'),
      el('p', { class: 'onboardingHint' }, 'Wrong account? ', el('a', { href: 'account.html#bgg' }, 'Change your BoardGameGeek username')));
  }

  function failedPanel(collection) {
    const retry = el('button', { type: 'button', class: 'primary-btn', onclick: async () => {
      retry.disabled = true;
      try {
        state.me = await api('/api/me/bgg/sync', { method: 'POST' });
      } catch (failure) {
        retry.disabled = false;
        alert(failure.message);
        return;
      }
      showBlocked();
    } }, 'Try again');
    return onboardingShell(
      el('div', { class: 'onboardingArt onboardingArtError', 'aria-hidden': 'true' }, icon('cloud_off', 'icon-large')),
      el('h2', { text: 'We couldn\'t import your collection' }),
      el('p', { class: collection.error ? 'onboardingError' : '', text: collection.error
        || 'Check that the username is right, that your collection is public on BoardGameGeek, and that some games are marked as owned.' }),
      el('div', { class: 'onboardingActions' }, retry,
        el('a', { class: 'secondary-btn', href: 'account.html#bgg' }, 'Change username')));
  }

  let pollTimer = null;

  function pollUntilReady() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      const me = await loadMe();
      if (!me) return pollUntilReady();
      state.me = me;
      if (chooseLibrary()) {
        location.reload();
        return;
      }
      showBlocked();
    }, 4000);
  }

  function showBlocked() {
    const hits = document.getElementById('hits');
    if (!hits) return;
    document.body.classList.add('is-onboarding');
    const me = state.me;
    let panel;
    if (!me?.user) {
      panel = welcomePanel();
    } else if (!me.user.bggUsername || !me.collection) {
      panel = linkPanel();
      if ((me.groups || []).length) pollUntilReady();
    } else if (me.collection.status === 'failed') {
      panel = failedPanel(me.collection);
    } else {
      panel = syncingPanel(me.collection);
      pollUntilReady();
    }
    hits.replaceChildren(panel);
    renderAccountButton();
    panel.querySelector('input')?.focus();
  }

  async function signOut() {
    try { await api('/api/auth/logout', { method: 'POST' }); } catch (error) { /* already signed out */ }
    storageSet(LIBRARY_KEY, null);
    if (window.caches) {
      const keys = await caches.keys();
      await Promise.all(keys.filter(key => key.endsWith('-data')).map(key => caches.delete(key)));
    }
  }

  const ready = (async () => {
    state.me = await loadMe();
    state.library = chooseLibrary();
    return state.me;
  })();

  function afterDom(callback) {
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', callback, { once: true });
    else callback();
  }

  ready.then(() => afterDom(() => {
    renderAccountButton();
    renderLibraryPicker();
  }));

  window.playChestSession = {
    ready,
    api,
    signOut,
    get me() { return state.me; },
    get user() { return state.me?.user || null; },
    get apiAvailable() { return state.apiAvailable; },
    getLibrary: () => state.library,
    libraryOptions,
    setLibrary,
    showBlocked,
    storageScope: () => (state.me?.user ? `:u${state.me.user.id}` : ''),
    initials,
  };
})();
