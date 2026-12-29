import { goto } from '$app/navigation';
import { resolve } from '$app/paths';

/** The Add page's way to a source's page, in one place a test can watch. */
export const navigation = {
	toSource: (name: string, options: Parameters<typeof goto>[1]): Promise<void> =>
		goto(resolve('/(lobby)/settings/sources/[name]', { name: encodeURIComponent(name) }), options)
};
