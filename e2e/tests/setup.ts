import { expect, test as setup } from '@playwright/test';
import { ADMIN, ADMIN_STATE } from './helpers.ts';

setup('first run: create the administrator', async ({ page }) => {
	await page.goto('/');
	await expect(page).toHaveURL(/\/setup$/);
	await expect(page.getByRole('heading', { name: 'Welcome to paperus' })).toBeVisible();
	await page.getByRole('button', { name: /Start new/ }).click();
	await page.getByLabel('Username').fill(ADMIN.username);
	await page.getByLabel('Password', { exact: true }).fill(ADMIN.password);
	await page.getByLabel('Password again').fill(ADMIN.password);
	await page.getByRole('button', { name: 'Create and start' }).click();

	// Then the machine learning service: none in these tests, so it does
	// not answer, and the step is skipped (skipped too when one is given to
	// try the ML settings against: PAPERUS_E2E_ML_URLS).
	await expect(page.getByRole('heading', { name: 'Machine learning' })).toBeVisible();
	if (!process.env.PAPERUS_E2E_ML_URLS) {
		await expect(page.getByText('The ML service does not answer.')).toBeVisible();
		await expect(page.getByRole('button', { name: 'Save and continue' })).toBeDisabled();
	}
	await page.getByRole('button', { name: 'Skip' }).click();

	// Then the optional OIDC login, skipped.
	await expect(page.getByRole('heading', { name: 'OIDC login' })).toBeVisible();
	await page.getByRole('button', { name: 'Skip' }).click();

	// And a first group, skipped too (the other tests start without one).
	await expect(page.getByRole('heading', { name: 'A first group' })).toBeVisible();
	await page.getByRole('button', { name: 'Skip' }).click();
	// The library: the first steps stay (without them it says "Nothing in the
	// library yet", at most for a moment here, until they are loaded).
	await expect(page.getByRole('heading', { name: 'Getting started' })).toBeVisible();

	// Setting up again is refused.
	const again = await page.request.post('/api/setup/admin', {
		data: { username: 'intruder', password: 'whatever-password' }
	});
	expect(again.status()).toBe(409);

	await page.context().storageState({ path: ADMIN_STATE });
});
