import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { describe, expect, it, vi } from 'vitest'
import { routes } from '../../app/routes'
import { SessionProvider } from '../../auth/context'
import { createSession } from '../../auth/session'
import { alice, api, credentials, reject, wireAuth } from '../../test/fixtures'
import { server } from '../../test/setup'

function mount(path: string, session = createSession()) {
  render(<SessionProvider service={session}><RouterProvider router={createMemoryRouter(routes, { initialEntries: [path] })} /></SessionProvider>)
  return userEvent.setup()
}

async function fillRegistration(user: ReturnType<typeof userEvent.setup>, overrides: Record<string, string> = {}) {
  const values = { first: 'Dana', last: 'Cohen', email: 'dana@example.test', password: 'secret-pass', confirm: 'secret-pass', ...overrides }
  await user.type(await screen.findByLabelText('First name'), values.first)
  await user.type(screen.getByLabelText('Last name'), values.last)
  await user.type(screen.getByLabelText('Email address'), values.email)
  await user.type(screen.getByLabelText('Password', { exact: true }), values.password)
  await user.type(screen.getByLabelText('Confirm password'), values.confirm)
  await user.click(screen.getByRole('button', { name: 'Create your account' }))
}

describe('registration', () => {
  it.each([
    ['missing first name', { first: ' ' }, 'This field is required.'],
    ['digits in a name', { last: 'C0hen' }, 'Use letters, spaces, hyphens, apostrophes or periods only.'],
    ['invalid email', { email: 'nope' }, 'Enter a valid email address.'],
    ['short password', { password: '123', confirm: '123' }, 'Use at least six characters.'],
    ['mismatched confirmation', { confirm: 'different' }, 'The passwords do not match.'],
  ])('rejects %s without calling the server', async (_name, overrides, message) => {
    const signup = vi.fn()
    server.use(http.post(api + '/auth/signup', () => { signup(); return HttpResponse.json({}) }))
    const user = mount('/register')
    await fillRegistration(user, overrides)
    expect(await screen.findByText(message)).toBeVisible()
    expect(signup).not.toHaveBeenCalled()
  })

  it('accepts Unicode names, trims them and never sends the confirmation field', async () => {
    const body = vi.fn()
    server.use(http.post(api + '/auth/signup', async ({ request }) => {
      body(await request.json())
      return HttpResponse.json({ confirmation_required: true, session: null })
    }))
    const user = mount('/register')
    await fillRegistration(user, { first: '  דנה ', last: 'כהן-לוי' })
    await screen.findByRole('heading', { name: 'Check your email' })
    expect(body).toHaveBeenCalledExactlyOnceWith({ email: 'dana@example.test', password: 'secret-pass', first_name: 'דנה', last_name: 'כהן-לוי' })
  })

  it('shows the server duplicate-account message', async () => {
    server.use(http.post(api + '/auth/signup', () => reject(422, 'signup_rejected')))
    const user = mount('/register')
    await fillRegistration(user)
    expect(await screen.findByRole('alert')).toHaveTextContent('We could not create this account')
  })
})

describe('account page', () => {
  async function account(profile: Record<string, unknown> = { first_name: 'Alice', last_name: 'Quinn' }) {
    wireAuth()
    server.use(http.get(api + '/auth/me', ({ request }) => request.headers.get('Authorization') === 'Bearer access-fixture'
      ? HttpResponse.json({ ...alice, ...profile }) : reject(401, 'invalid_session')))
    const session = createSession()
    await session.authenticate('sign-in', credentials)
    return mount('/account', session)
  }

  it('shows initials, a read-only email and saves an edited name through the allowlisted contract', async () => {
    const patch = vi.fn()
    const user = await account()
    server.use(http.patch(api + '/auth/me', async ({ request }) => {
      const sent = await request.json()
      patch(sent)
      return HttpResponse.json({ ...alice, first_name: 'Alicia', last_name: 'Quinn', display_name: 'Alicia Quinn' })
    }))
    expect(await screen.findByText('AQ')).toBeVisible()
    expect(screen.getByText('alice@example.test')).toBeVisible()
    expect(screen.queryByLabelText('Email address')).toBeNull()
    const first = screen.getByLabelText('First name')
    await user.clear(first)
    await user.type(first, ' Alicia ')
    await user.click(screen.getByRole('button', { name: 'Save profile' }))
    expect(await screen.findByText('Profile saved.')).toBeVisible()
    expect(patch).toHaveBeenCalledExactlyOnceWith({ first_name: 'Alicia', last_name: 'Quinn' })
    await waitFor(() => expect(screen.getByText('AQ')).toBeVisible())
  })

  it('lets a legacy account without names complete its profile and validates before saving', async () => {
    const user = await account({ first_name: null, last_name: null, display_name: null })
    expect(await screen.findByText(/has no name yet/)).toBeVisible()
    expect(screen.getByLabelText('First name')).toHaveValue('')
    await user.click(screen.getByRole('button', { name: 'Save profile' }))
    expect(await screen.findAllByText('This field is required.')).toHaveLength(2)
  })

  it('changes the password only after local validation and reports a wrong current password', async () => {
    const call = vi.fn()
    const user = await account()
    server.use(http.post(api + '/auth/password', async ({ request }) => {
      const body = await request.json() as { current_password: string }
      call(body)
      return body.current_password === 'right-one' ? new HttpResponse(null, { status: 204 }) : reject(403, 'invalid_current_password')
    }))
    const form = (await screen.findByRole('heading', { name: 'Change password' })).closest('section')!
    const field = (label: string) => within(form).getByLabelText(label, { exact: true })
    await user.type(field('Current password'), 'wrong')
    await user.type(field('New password'), 'new-secret')
    await user.type(field('Confirm new password'), 'mismatch')
    await user.click(within(form).getByRole('button', { name: 'Change password' }))
    expect(await within(form).findByText('The passwords do not match.')).toBeVisible()
    expect(call).not.toHaveBeenCalled()
    await user.clear(field('Confirm new password'))
    await user.type(field('Confirm new password'), 'new-secret')
    await user.click(within(form).getByRole('button', { name: 'Change password' }))
    expect(await within(form).findByRole('alert')).toHaveTextContent('The current password is not correct.')
    await user.clear(field('Current password'))
    await user.type(field('Current password'), 'right-one')
    await user.click(within(form).getByRole('button', { name: 'Change password' }))
    expect(await within(form).findByText(/Password changed/)).toBeVisible()
    expect(field('Current password')).toHaveValue('')
  })
})
