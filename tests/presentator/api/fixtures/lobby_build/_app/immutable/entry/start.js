export function start(element) {
	element.dataset.started = 'true';
}

export const announcer =
	'<div id="svelte-announcer" aria-live="assertive" aria-atomic="true" style="position: absolute; left: 0; top: 0; width: 1px; height: 1px"></div>';
