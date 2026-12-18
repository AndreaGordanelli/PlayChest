// Account page: sign in / register, BoardGameGeek link, groups and invites.
(() => {
  const session = window.playChestSession;
  const main = document.getElementById('accountMain');
  const params = new URLSearchParams(location.search);
  let inviteToken = params.get('invite');
  const LIBRARY_KEY = 'playchestLibrary';

  let me = null;
  let pollTimer = null;
  const openGroups = new Set();

  // ------------------------------------------------------------- helpers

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

  const icon = (name, extra = 'icon-small') =>
    el('span', { class: `material-symbols-rounded ${extra}`, 'aria-hidden': 'true', text: name });

  function field(label, input, hint) {
    return el('label', { class: 'field' }, el('span', { text: label }), input, hint ? el('small', { text: hint }) : null);
  }

  function toast(message) {
    document.querySelector('.toast')?.remove();
    const node = el('div', { class: 'toast', role: 'status', text: message });
    document.body.append(node);
    setTimeout(() => node.remove(), 2600);
  }

  function relativeTime(iso) {
    if (!iso) return '';
    const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (seconds < 90) return 'just now';
    const units = [[60, 'minute'], [24, 'hour'], [30, 'day'], [12, 'month']];
    let value = seconds / 60;
    for (let i = 0; i < units.length; i++) {
      const [size, unit] = units[i];
      if (value < size || i === units.length - 1) {
        const rounded = Math.round(value);
        return `${rounded} ${unit}${rounded === 1 ? '' : 's'} ago`;
      }
      value /= size;
    }
    return '';
  }

  function hue(id) {
    return (Number(id) * 67) % 360;
  }

  // Runs a form submit with a disabled button and an inline error.
  function bindForm(form, handler) {
    const error = el('p', { class: 'formError', role: 'alert', hidden: true });
    form.append(error);
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const button = form.querySelector('button[type="submit"]');
      if (button) button.disabled = true;
      error.hidden = true;
      try {
        await handler(new FormData(form));
      } catch (failure) {
        error.textContent = failure.message;
        error.hidden = false;
      } finally {
        if (button && button.isConnected) button.disabled = false;
      }
    });
    return form;
  }

  function openLibrary(id) {
    try { localStorage.setItem(LIBRARY_KEY, id); } catch (error) { /* private mode */ }
    location.href = './';
  }

  // ----------------------------------------------------------- signed out

  async function invitePreview() {
    if (!inviteToken) return null;
    try {
      return await session.api(`/api/invites/${encodeURIComponent(inviteToken)}`);
    } catch (error) {
      return { error: error.message };
    }
  }

  function renderAuth(invite) {
    let mode = params.get('mode') === 'register' && me.signupsEnabled ? 'register' : 'login';
    const card = el('section', { class: 'card authCard' });

    const draw = () => {
      const tabs = me.signupsEnabled ? el('div', { class: 'authTabs', role: 'tablist' },
        ['login', 'register'].map(value => el('button', {
          type: 'button', role: 'tab', 'aria-selected': String(mode === value),
          onclick: () => { mode = value; draw(); },
        }, value === 'login' ? 'Sign in' : 'Create account'))) : null;

      const email = el('input', { type: 'email', name: 'email', autocomplete: 'email', required: true });
      const password = el('input', {
        type: 'password', name: 'password', required: true, minlength: mode === 'register' ? '8' : null,
        autocomplete: mode === 'register' ? 'new-password' : 'current-password',
      });
      const form = el('form', { class: 'stackForm' });
      if (mode === 'register') {
        form.append(
          field('Your name', el('input', { type: 'text', name: 'displayName', autocomplete: 'nickname', required: true, maxlength: '40' }),
            'Shown to people in your groups.'),
          field('Email', email),
          field('Password', password, 'At least 8 characters.'),
          field('BoardGameGeek username (optional)', el('input', {
            type: 'text', name: 'bggUsername', autocomplete: 'off', maxlength: '50', placeholder: 'e.g. boardgamer42',
          }), 'We import the games you mark as owned. You can add it later.'),
          el('button', { type: 'submit', class: 'primary-btn' }, 'Create account'));
      } else {
        form.append(field('Email', email), field('Password', password),
          el('button', { type: 'submit', class: 'primary-btn' }, 'Sign in'));
      }
      bindForm(form, async data => {
        const body = Object.fromEntries(data.entries());
        if (!body.bggUsername) delete body.bggUsername;
        me = await session.api(mode === 'register' ? '/api/auth/register' : '/api/auth/login', { method: 'POST', body });
        if (!inviteToken) {
          location.href = './';
          return;
        }
        render();
      });

      const heading = invite && !invite.error
        ? el('p', { class: 'onboardingHint', style: 'text-align:center;margin:0' },
          `${invite.ownerName || 'Someone'} invited you to join `, el('strong', { text: invite.groupName }),
          mode === 'register' ? '. Create an account to accept.' : '. Sign in to accept.')
        : null;

      card.replaceChildren(...[
        el('h1', { text: mode === 'register' ? 'Create your account' : 'Welcome back' }),
        heading,
        invite?.error ? el('p', { class: 'formError', text: invite.error }) : null,
        tabs, form,
        !me.signupsEnabled ? el('p', { class: 'onboardingHint', text: 'Sign-ups are closed on this server. Ask the admin for an account.' }) : null,
      ].filter(Boolean));
      card.querySelector('input')?.focus();
    };
    draw();
    main.replaceChildren(card);
  }

  // ------------------------------------------------------------ signed in

  function inviteBanner(invite) {
    if (!invite) return null;
    if (invite.error) {
      return el('div', { class: 'inviteBanner' }, icon('link_off', 'icon-medium'), el('p', { text: invite.error }));
    }
    if (invite.alreadyMember) {
      return el('div', { class: 'inviteBanner' }, icon('check_circle', 'icon-medium'),
        el('p', {}, 'You are already in ', el('strong', { text: invite.groupName }), '.'),
        el('button', { type: 'button', class: 'primary-btn', onclick: () => openLibrary(`group:${invite.groupId}`) }, 'Open its library'));
    }
    const join = el('button', { type: 'button', class: 'primary-btn', onclick: async () => {
      join.disabled = true;
      try {
        const group = await session.api(`/api/invites/${encodeURIComponent(inviteToken)}/accept`, { method: 'POST' });
        history.replaceState(null, '', 'account.html#groups');
        inviteToken = null;
        openGroups.add(group.id);
        toast(`You joined ${group.name}`);
        await refresh();
      } catch (failure) {
        join.disabled = false;
        toast(failure.message);
      }
    } }, icon('group_add'), 'Join group');
    return el('div', { class: 'inviteBanner' }, icon('mail', 'icon-medium'),
      el('p', {}, el('strong', { text: invite.ownerName || 'Someone' }), ' invited you to join ',
        el('strong', { text: invite.groupName }), ` (${invite.memberCount} member${invite.memberCount === 1 ? '' : 's'}).`),
      join);
  }

  function profileCard() {
    const user = me.user;
    const nameForm = bindForm(el('form', { class: 'inlineForm', hidden: true },
      el('input', { type: 'text', name: 'displayName', value: user.displayName, maxlength: '40', required: true, 'aria-label': 'Your name' }),
      el('button', { type: 'submit', class: 'primary-btn' }, 'Save')), async data => {
      me = await session.api('/api/me', { method: 'PATCH', body: { displayName: data.get('displayName') } });
      toast('Name updated');
      render();
    });
    return el('section', { class: 'card', id: 'profile' },
      el('div', { class: 'profileRow' },
        el('span', { class: 'avatar', text: session.initials(user.displayName) }),
        el('div', { class: 'memberInfo' }, el('strong', { text: user.displayName }), el('span', { text: user.email })),
        el('button', { type: 'button', class: 'secondary-btn', onclick: () => {
          nameForm.hidden = !nameForm.hidden;
          if (!nameForm.hidden) nameForm.querySelector('input').focus();
        } }, 'Edit name'),
        el('button', { type: 'button', class: 'secondary-btn', onclick: async () => {
          await session.signOut();
          location.href = './';
        } }, 'Sign out')),
      nameForm);
  }

  function bggCard() {
    const collection = me.collection;
    const linked = Boolean(me.user.bggUsername);
    const usernameForm = bindForm(el('form', { class: 'inlineForm', hidden: linked },
      el('input', { type: 'text', name: 'username', value: me.user.bggUsername || '', maxlength: '50', required: true,
        placeholder: 'BoardGameGeek username', 'aria-label': 'BoardGameGeek username', autocomplete: 'off' }),
      el('button', { type: 'submit', class: 'primary-btn' }, linked ? 'Save and import' : 'Link and import')), async data => {
      me = await session.api('/api/me/bgg', { method: 'PUT', body: { username: data.get('username') } });
      toast('Importing your collection…');
      render();
    });

    let status = null;
    if (linked && collection) {
      const labels = { ready: 'Up to date', queued: 'Waiting to import', syncing: 'Importing…', failed: 'Import failed' };
      const details = [];
      if (collection.gameCount) details.push(`${collection.gameCount.toLocaleString()} games`);
      if (collection.syncedAt) details.push(`synced ${relativeTime(collection.syncedAt)}`);
      status = el('div', { class: 'bggStatus' },
        el('span', { class: 'statusPill', 'data-status': collection.status, text: labels[collection.status] || collection.status }),
        el('span', { text: details.join(' · ') }));
    }

    const actions = linked ? el('div', { class: 'groupActions' },
      el('button', { type: 'button', class: 'secondary-btn', disabled: ['queued', 'syncing'].includes(collection?.status),
        onclick: async event => {
          event.currentTarget.disabled = true;
          try {
            me = await session.api('/api/me/bgg/sync', { method: 'POST' });
            toast('Refreshing from BoardGameGeek…');
          } catch (failure) {
            toast(failure.message);
          }
          render();
        } }, icon('sync'), 'Sync now'),
      el('button', { type: 'button', class: 'secondary-btn', onclick: () => {
        usernameForm.hidden = !usernameForm.hidden;
        if (!usernameForm.hidden) usernameForm.querySelector('input').select();
      } }, 'Change username'),
      el('span', { class: 'spacer' }),
      el('button', { type: 'button', class: 'secondary-btn dangerBtn', onclick: async () => {
        if (!confirm('Unlink your BoardGameGeek account? Your games disappear from your groups until you link again.')) return;
        me = await session.api('/api/me/bgg', { method: 'DELETE' });
        render();
      } }, 'Unlink')) : null;

    return el('section', { class: 'card', id: 'bgg' },
      el('div', { class: 'cardHeader' }, icon('casino', 'icon-medium'),
        el('div', {},
          el('h2', { text: 'BoardGameGeek' }),
          el('p', {}, linked ? 'Collection of ' : 'Link the account that holds your collection. It needs to be public.',
            linked ? el('strong', { text: me.user.bggUsername }) : null))),
      status,
      collection?.status === 'failed' && collection.error ? el('p', { class: 'formError', text: collection.error }) : null,
      collection?.status === 'ready' && collection.error
        ? el('p', { class: 'onboardingHint', text: `Last refresh failed (${collection.error}). Showing the previous import.` }) : null,
      usernameForm, actions);
  }

  async function loadGroupBody(group, body) {
    body.replaceChildren(el('div', { class: 'loading', style: 'padding:16px' }, el('span', { class: 'loadingSpinner' })));
    let detail;
    try {
      detail = await session.api(`/api/groups/${group.id}`);
    } catch (failure) {
      body.replaceChildren(el('p', { class: 'formError', text: failure.message }));
      return;
    }
    const isOwner = detail.role === 'owner';
    // Keep the header counts in step with the freshly loaded detail.
    const summaryMeta = body.closest('details')?.querySelector('.groupName span');
    if (summaryMeta) summaryMeta.textContent = groupMeta(detail.members.length, detail.gameCount);
    const memberStatus = member => {
      if (member.collectionStatus === 'unlinked') return 'No BoardGameGeek account linked';
      if (member.collectionStatus === 'ready') return `@${member.bggUsername} · ${member.gameCount.toLocaleString()} games`;
      if (member.collectionStatus === 'failed') return `@${member.bggUsername} · import failed`;
      return `@${member.bggUsername} · importing…`;
    };

    const members = el('ul', { class: 'memberList' }, detail.members.map(member => el('li', { class: 'memberRow' },
      el('span', { class: 'avatar', text: session.initials(member.displayName) }),
      el('div', { class: 'memberInfo' },
        el('strong', { text: member.id === me.user.id ? `${member.displayName} (you)` : member.displayName }),
        el('span', { text: memberStatus(member) })),
      member.role === 'owner' ? el('span', { class: 'roleBadge', text: 'Owner' }) : null,
      isOwner && member.role !== 'owner' ? el('button', {
        type: 'button', class: 'iconBtn', title: `Remove ${member.displayName}`, 'aria-label': `Remove ${member.displayName}`,
        onclick: async () => {
          if (!confirm(`Remove ${member.displayName} from ${detail.name}?`)) return;
          await session.api(`/api/groups/${group.id}/members/${member.id}`, { method: 'DELETE' });
          toast(`${member.displayName} removed`);
          loadGroupBody(group, body);
        },
      }, icon('person_remove')) : null)));

    const inviteSlot = el('div');
    const inviteButton = el('button', { type: 'button', class: 'secondary-btn', onclick: async () => {
      inviteButton.disabled = true;
      try {
        const invite = await session.api(`/api/groups/${group.id}/invites`, { method: 'POST' });
        const url = new URL(`account.html?invite=${encodeURIComponent(invite.token)}`, location.href).toString();
        const input = el('input', { type: 'text', readonly: true, value: url, 'aria-label': 'Invite link' });
        const copy = el('button', { type: 'button', class: 'primary-btn', onclick: async () => {
          try {
            await navigator.clipboard.writeText(url);
          } catch (error) {
            input.select();
            document.execCommand('copy');
          }
          toast('Invite link copied');
        } }, icon('content_copy'), 'Copy');
        inviteSlot.replaceChildren(
          el('div', { class: 'inviteBox' }, input, copy),
          el('p', { class: 'onboardingHint', style: 'margin:6px 0 0', text: 'Anyone with this link can join for the next 7 days.' }));
        input.select();
      } catch (failure) {
        toast(failure.message);
      } finally {
        inviteButton.disabled = false;
      }
    } }, icon('link'), 'Invite people');

    const actions = el('div', { class: 'groupActions' },
      el('button', { type: 'button', class: 'primary-btn', disabled: !detail.available,
        title: detail.available ? null : 'The library is built once a member has an imported collection',
        onclick: () => openLibrary(`group:${group.id}`) }, icon('auto_stories'),
      detail.available ? `Open library · ${detail.gameCount.toLocaleString()} games` : 'Library not ready yet'),
      inviteButton,
      el('span', { class: 'spacer' }),
      isOwner ? el('button', { type: 'button', class: 'secondary-btn', onclick: async () => {
        const name = prompt('Rename group', detail.name);
        if (!name || name === detail.name) return;
        try {
          await session.api(`/api/groups/${group.id}`, { method: 'PATCH', body: { name } });
          await refresh();
        } catch (failure) { toast(failure.message); }
      } }, 'Rename') : null,
      el('button', { type: 'button', class: 'secondary-btn dangerBtn', onclick: async () => {
        const question = isOwner
          ? `Delete ${detail.name} for everyone? Members keep their own collections.`
          : `Leave ${detail.name}?`;
        if (!confirm(question)) return;
        try {
          if (isOwner) await session.api(`/api/groups/${group.id}`, { method: 'DELETE' });
          else await session.api(`/api/groups/${group.id}/members/${me.user.id}`, { method: 'DELETE' });
          openGroups.delete(group.id);
          await refresh();
        } catch (failure) { toast(failure.message); }
      } }, isOwner ? 'Delete group' : 'Leave'));

    body.replaceChildren(members, inviteSlot, actions);

    // A new member's games are merged in the background; check back shortly.
    const waiting = !detail.available || detail.building
      || detail.members.some(member => ['queued', 'syncing'].includes(member.collectionStatus));
    if (waiting) {
      setTimeout(() => {
        if (body.isConnected && body.closest('details')?.open && !body.querySelector('.inviteBox')) {
          loadGroupBody(group, body);
        }
      }, 3000);
    }
  }

  function groupMeta(memberCount, gameCount) {
    return `${memberCount} member${memberCount === 1 ? '' : 's'} · ${(gameCount || 0).toLocaleString()} games`;
  }

  function groupItem(group) {
    const body = el('div', { class: 'groupBody' });
    const item = el('details', { class: 'groupItem', open: openGroups.has(group.id) },
      el('summary', {},
        el('span', { class: 'groupIcon', style: `--groupHue:${hue(group.id)}`, text: group.name.slice(0, 1).toUpperCase() }),
        el('span', { class: 'groupName' },
          el('strong', { text: group.name }),
          el('span', { text: groupMeta(group.memberCount, group.gameCount) })),
        group.role === 'owner' ? el('span', { class: 'roleBadge', text: 'Owner' }) : null,
        icon('expand_more', 'icon-medium chevron')),
      body);
    item.addEventListener('toggle', () => {
      if (item.open) {
        openGroups.add(group.id);
        loadGroupBody(group, body);
      } else {
        openGroups.delete(group.id);
      }
    });
    if (item.open) loadGroupBody(group, body);
    return el('li', {}, item);
  }

  function groupsCard() {
    const createForm = bindForm(el('form', { class: 'inlineForm', hidden: me.groups.length > 0 },
      el('input', { type: 'text', name: 'name', maxlength: '60', required: true, placeholder: 'Group name, e.g. Thursday game club', 'aria-label': 'Group name' }),
      el('button', { type: 'submit', class: 'primary-btn' }, 'Create group')), async data => {
      const group = await session.api('/api/groups', { method: 'POST', body: { name: data.get('name') } });
      openGroups.add(group.id);
      toast(`${group.name} created. Invite people next.`);
      await refresh();
    });
    return el('section', { class: 'card', id: 'groups' },
      el('div', { class: 'cardHeader' }, icon('groups', 'icon-medium'),
        el('div', {}, el('h2', { text: 'Groups' }),
          el('p', { text: 'Everyone in a group sees one library with all the members\' games.' })),
        me.groups.length ? el('button', { type: 'button', class: 'secondary-btn cardHeaderAction', onclick: () => {
          createForm.hidden = !createForm.hidden;
          if (!createForm.hidden) createForm.querySelector('input').focus();
        } }, icon('add'), 'New group') : null),
      createForm,
      me.groups.length
        ? el('ul', { class: 'groupList' }, me.groups.map(groupItem))
        : el('p', { class: 'emptyState', text: 'You are not in a group yet. Create one, or open an invite link a friend sent you.' }));
  }

  function dangerCard() {
    const passwordForm = bindForm(el('form', { class: 'stackForm' },
      field('Current password', el('input', { type: 'password', name: 'currentPassword', autocomplete: 'current-password', required: true })),
      field('New password', el('input', { type: 'password', name: 'newPassword', autocomplete: 'new-password', minlength: '8', required: true }),
        'Other devices are signed out.'),
      el('button', { type: 'submit', class: 'secondary-btn' }, 'Change password')), async data => {
      await session.api('/api/me/password', { method: 'POST', body: Object.fromEntries(data.entries()) });
      passwordForm.reset();
      toast('Password changed');
    });
    const deleteForm = bindForm(el('form', { class: 'stackForm' },
      field('Confirm with your password', el('input', { type: 'password', name: 'password', autocomplete: 'current-password', required: true }),
        'Deletes your account, your notes and saved nights, and any groups you own.'),
      el('button', { type: 'submit', class: 'secondary-btn dangerBtn' }, 'Delete my account')), async data => {
      if (!confirm('Delete your account for good?')) return;
      await session.api('/api/me', { method: 'DELETE', body: { password: data.get('password') } });
      await session.signOut();
      location.href = './';
    });
    return el('details', { class: 'card dangerZone' },
      el('summary', { text: 'Password and account' }),
      el('div', { class: 'dangerGrid' }, passwordForm, deleteForm));
  }

  let firstRender = true;

  async function renderSignedIn() {
    const invite = await invitePreview();
    if (firstRender && me.groups.length === 1) openGroups.add(me.groups[0].id);
    firstRender = false;
    main.replaceChildren(...[
      el('h1', { text: 'Account' }),
      inviteBanner(invite),
      profileCard(),
      bggCard(),
      groupsCard(),
      dangerCard()].filter(Boolean));
    if (location.hash) document.querySelector(location.hash)?.scrollIntoView({ block: 'start' });
    schedulePoll();
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    const busy = ['queued', 'syncing'].includes(me.collection?.status);
    if (!busy) return;
    pollTimer = setTimeout(refresh, 4000);
  }

  async function refresh() {
    me = await session.api('/api/me');
    render();
  }

  async function render() {
    if (!session.apiAvailable) {
      main.replaceChildren(el('section', { class: 'onboarding' },
        el('h2', { text: 'Accounts are not available here' }),
        el('p', { text: 'This copy of PlayChest is a static site. Run it with Docker to let people sign up, link their BoardGameGeek accounts and create groups.' }),
        el('div', { class: 'onboardingActions' }, el('a', { class: 'primary-btn', href: './' }, 'Back to the library'))));
      return;
    }
    if (!me?.user) {
      renderAuth(await invitePreview());
      return;
    }
    await renderSignedIn();
  }

  session.ready.then(payload => {
    me = payload;
    render();
  });
})();
