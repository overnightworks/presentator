import { goto } from '$app/navigation';
import { expect, test, vi } from 'vitest';

import { navigation } from './navigation.ts';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

test("a source's address carries its name escaped", async () => {
	await navigation.toSource('q&a ?#%/', { replace: true });

	expect(goto).toHaveBeenCalledWith('/settings/sources/q%26a%20%3F%23%25%2F', { replace: true });
});
