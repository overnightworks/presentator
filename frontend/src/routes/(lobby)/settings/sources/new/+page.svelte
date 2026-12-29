<script lang="ts">
	import { flushSync, untrack } from 'svelte';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { Refused } from '#lib/api/client.ts';
	import {
		type AccessKind,
		checkConnection,
		type ConnectionCheckView,
		createSource,
		type CreatedSourceView,
		openKeyDraft,
		readAccess,
		type SourceProbe
	} from '#lib/api/sources.ts';
	import ActionButton from '#lib/ActionButton.svelte';
	import CopyValue from '#lib/CopyValue.svelte';
	import { navigation } from '#lib/navigation.ts';
	import { type CheckBanner, checkBanner, refusalWords } from '#lib/source.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const words = $derived(data.words);

	let name = $state('');
	let url = $state('');
	let secret = $state('');
	let folder = $state('');
	let owner = $state('');
	let draft = $state(untrack(() => data.draft));
	// What the server said the typed address needs. Only the latest lookup may write it.
	type Lookup =
		| { state: 'idle' }
		| { state: 'pending' }
		| { state: 'failed' }
		| { state: 'answered'; url: string; access: AccessKind | null };
	let lookup = $state<Lookup>({ state: 'idle' });
	let generation = 0;
	// Undefined: no usable answer for the current text. Null: answered, no access.
	const known = $derived(
		lookup.state === 'answered' && lookup.url === url ? lookup.access : undefined
	);
	// What the last check found, and the proof a create needs from it.
	let banner = $state<CheckBanner | null>(null);
	let fingerprint = $state<string | null>(null);
	let refusal = $state<string | null>(null);
	// Which request runs; both buttons are disabled meanwhile.
	let running = $state<'check' | 'create' | null>(null);
	const pending = $derived(running !== null);
	// The only place the webhook secret lives: this page's memory.
	let created = $state<CreatedSourceView | null>(null);

	// Back to the entry a create replaced loads this route under the source's
	// address; the source's own page is what that address shows. Checked once,
	// here: a reactive check would fire right after a create and destroy the
	// one-time display. This page makes no other shallow navigation.
	const sourceInAddress = page.shallow?.params?.name;
	if (sourceInAddress !== undefined) {
		void navigation.toSource(sourceInAddress, { replace: true });
	}

	// Only a key or a web address names a part of its repository.
	const offersFolder = $derived(known === 'ssh-deploy-key' || known === 'https-token');

	const probe = (): SourceProbe => ({
		url,
		secret: known === 'https-token' && secret !== '' ? secret : null,
		key_draft_id: draft.id
	});

	async function lookUp(address: string): Promise<void> {
		generation += 1;
		const mine = generation;
		if (address.trim() === '') {
			lookup = { state: 'idle' };
			return;
		}
		lookup = { state: 'pending' };
		try {
			const access = await readAccess(fetch, address);
			if (mine !== generation) {
				return;
			}
			lookup = { state: 'answered', url: address, access };
			if (access !== 'https-token') {
				secret = '';
			}
			if (access !== 'https-token' && access !== 'ssh-deploy-key') {
				folder = '';
			}
		} catch {
			if (mine === generation) {
				lookup = { state: 'failed' };
			}
		}
	}

	// What a check found was for the address it read; an edit leaves nothing of it.
	function editAddress(address: string): Promise<void> {
		banner = null;
		fingerprint = null;
		refusal = null;
		return lookUp(address);
	}

	// A refusal is the person's to fix; anything else is a failure to show loudly.
	function refused(failure: unknown): void {
		if (!(failure instanceof Refused)) {
			throw failure;
		}
		refusal = refusalWords(failure.reason, words);
	}

	// The draft may have been used or replaced since it was shown.
	async function reloadDraft(): Promise<void> {
		draft = await openKeyDraft(fetch, window.location);
	}

	async function work(request: 'check' | 'create', attempt: () => Promise<void>): Promise<void> {
		running = request;
		refusal = null;
		try {
			try {
				await attempt();
				if (created !== null) {
					return;
				}
			} catch (failure) {
				refused(failure);
			}
			await reloadDraft();
		} finally {
			running = null;
		}
	}

	const check = (): Promise<void> =>
		work('check', async () => {
			banner = null;
			fingerprint = null;
			const mine = generation;
			let found: ConnectionCheckView;
			try {
				found = await checkConnection(fetch, probe());
			} catch (failure) {
				// A refusal for an address the person has since edited is not theirs to read.
				if (failure instanceof Refused && mine !== generation) {
					return;
				}
				throw failure;
			}
			if (mine !== generation) {
				return;
			}
			banner = checkBanner(found, words);
			fingerprint = found.fingerprint;
		});

	function create(event: SubmitEvent): Promise<void> {
		event.preventDefault();
		return work('create', async () => {
			// Create is disabled until a check answered with a fingerprint.
			created = await createSource(fetch, {
				...probe(),
				name,
				folder: offersFolder ? folder : '',
				owner,
				fingerprint: fingerprint as string
			});
			secret = '';
			banner = null;
			fingerprint = null;
			// The bar takes the source's address with no new history entry and no
			// state, so Back and a reload meet the source's page, never the secret.
			await navigation.toSource(created.name, { shallow: true, replace: true, state: {} });
		});
	}

	// A page kept by the back/forward cache is shown again as it was left, so it
	// leaves nothing to show: the form is empty before the page is frozen.
	function forget(): void {
		created = null;
		name = '';
		url = '';
		generation += 1;
		lookup = { state: 'idle' };
		secret = '';
		folder = '';
		owner = '';
		banner = null;
		fingerprint = null;
		refusal = null;
		flushSync();
	}
</script>

<svelte:head>
	<!-- A template literal: a bare interpolation compiles to a `?? ''` branch no page reaches. -->
	<title>{`${words['sourceNew.title']}`}</title>
</svelte:head>
<svelte:window onpagehide={forget} />

<a class="back" href={resolve('/(lobby)/settings/sources')}>{words['sourceNew.back']}</a>
{#if created === null}
	<h1>{words['sourceNew.title']}</h1>
	<form class="form" onsubmit={create}>
		<div class="fld">
			<label for="source-name">{words['sourceNew.name']}</label>
			<input
				class="control"
				id="source-name"
				name="name"
				autocomplete="off"
				required
				bind:value={name}
			/>
		</div>
		<div class="fld">
			<label for="source-url">{words['sourceNew.url']}</label>
			<input
				class="control"
				id="source-url"
				name="url"
				autocomplete="off"
				spellcheck="false"
				required
				bind:value={url}
				oninput={(event) => editAddress(event.currentTarget.value)}
			/>
		</div>
		{#if lookup.state === 'pending'}
			<p class="muted" role="status">{words['sourceNew.kindPending']}</p>
		{:else if lookup.state === 'failed'}
			<div class="banner" data-banner="fail" role="alert">
				<span class="state" data-state="failed"><i></i></span>
				<div>
					<p>{words['sourceNew.kindFailed']}</p>
					<button class="btn secondary" type="button" onclick={() => lookUp(url)}
						>{words['sourceNew.kindRetry']}</button
					>
				</div>
			</div>
		{/if}
		{#if offersFolder}
			<div class="fld">
				<label for="source-folder">{words['sourceNew.folderOptional']}</label>
				<input
					class="control"
					id="source-folder"
					name="folder"
					autocomplete="off"
					spellcheck="false"
					bind:value={folder}
				/>
			</div>
		{/if}
		<div class="fld">
			<label for="source-owner">{words['sourceNew.owner']}</label>
			<input
				class="control"
				id="source-owner"
				name="owner"
				autocomplete="off"
				spellcheck="false"
				aria-describedby="source-owner-hint"
				bind:value={owner}
			/>
			<span id="source-owner-hint" class="muted">{words['sourceNew.ownerHint']}</span>
		</div>
		{#if known === 'https-token'}
			<div class="fld">
				<span class="lb">
					<label for="source-secret">{words['sourceNew.secret']}</label>
					<button
						class="info"
						type="button"
						popovertarget="secret-hint"
						aria-label={words['sourceNew.secretInfo']}
					>
						<svg viewBox="0 0 24 24" aria-hidden="true">
							<circle cx="12" cy="12" r="9" />
							<path d="M12 11v5M12 7.5v.01" />
						</svg>
					</button>
				</span>
				<input
					class="control"
					id="source-secret"
					name="secret"
					type="password"
					autocomplete="new-password"
					bind:value={secret}
				/>
				<span id="secret-hint" class="hint" popover="auto">{words['sourceNew.secretInfo']}</span>
			</div>
		{:else if known === 'ssh-deploy-key'}
			<div class="fld">
				<h2 class="lb" id="deploy-key-label">{words['sourceNew.deployKeyHeading']}</h2>
				<span class="muted">{words['sourceNew.deployKeyHint']}</span>
				<CopyValue
					value={draft.public_key}
					label={words['sourceNew.copy']}
					labelledby="deploy-key-label"
				/>
			</div>
		{/if}
		<p class="muted">{words['sourceNew.webhookLater']}</p>
		{#if refusal !== null}
			<div class="banner" data-banner="fail" role="alert">
				<span class="state" data-state="failed"><i></i></span>
				<p>{refusal}</p>
			</div>
		{/if}
		{#if banner !== null}
			<div class="banner" data-banner={banner.shape} role="status">
				<span class="state" data-state={banner.shape === 'ok' ? 'ready' : 'failed'}><i></i></span>
				<div>
					<p><span class="state-word">{banner.state}</span>{` ${banner.message}`}</p>
					{#if banner.detail !== null}
						<p><samp>{banner.detail}</samp></p>
					{/if}
				</div>
			</div>
		{/if}
		<div class="actions">
			<ActionButton
				variant="secondary"
				label={words['sourceNew.check']}
				busyWord={words['sourceNew.busyCheck']}
				busy={running === 'check'}
				disabled={pending || known === undefined}
				onclick={check}
			/>
			<ActionButton
				variant="primary"
				type="submit"
				label={words['sourceNew.create']}
				busyWord={words['sourceNew.busyCreate']}
				busy={running === 'create'}
				disabled={pending || fingerprint === null}
			/>
		</div>
	</form>
{:else}
	<!-- Template literals: a bare interpolation in a text compiles to a `?? ''` branch no page reaches. -->
	<h1><span class="as-typed">{`${created.name}`}</span>{` ${words['sourceNew.created']}`}</h1>
	<section class="sec">
		<h2>{words['sourceNew.webhook']}</h2>
		<div class="fld">
			<span class="lb" id="hook-address-label">{words['sourceNew.webhookAddress']}</span>
			<CopyValue
				value={created.hook_url}
				label={words['sourceNew.copy']}
				labelledby="hook-address-label"
			/>
		</div>
		<div class="fld">
			<span class="lb" id="hook-secret-label"
				>{words['sourceNew.webhookSecret']}<span class="once">{words['sourceNew.webhookOnce']}</span></span
			>
			<CopyValue
				value={created.webhook_secret}
				label={words['sourceNew.copy']}
				labelledby="hook-secret-label"
			/>
		</div>
		<p class="muted">{words['sourceNew.webhookPayload']}</p>
	</section>
	<div class="actions">
		<a
			class="btn primary"
			href={resolve('/(lobby)/settings/sources/[name]', { name: created.name })}
			rel="external"
			data-sveltekit-reload>{words['sourceNew.createdDone']}</a
		>
	</div>
	<output class="toast"
		><span class="state" data-state="ready"><i></i></span>{words['sourceNew.createdToast']}</output
	>
{/if}

<style>
	h1 {
		margin: 8px 0 16px;
		font-size: 22px;
		overflow-wrap: anywhere;
	}
	.form {
		display: flex;
		flex-direction: column;
		gap: 14px;
		max-width: 520px;
	}
	h2.lb {
		margin: 0;
		font-weight: 400;
	}
	.banner {
		margin-bottom: 0;
	}
	.banner .state {
		margin-top: 3px;
	}
	.banner p {
		margin: 0 0 4px;
		overflow-wrap: anywhere;
	}
	.state-word {
		font-weight: 600;
	}
	.banner samp {
		font-family: ui-monospace, 'SFMono-Regular', Menlo, Consolas, monospace;
		font-size: 0.85em;
		white-space: pre-wrap;
	}
</style>
