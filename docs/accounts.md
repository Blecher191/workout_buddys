# Accounts, invitations and profiles

How registration works, what it protects, and what it does not. Implements issue #12. Local and test use only: **no real person may be enrolled, trials included, until issue #22 is resolved.**

## Registration

1. The product owner issues an invitation for one email address. It works once and expires after seven days. The database keeps only a SHA-256 digest of its secret.
2. The person sends their email, a password and the invitation to `POST /auth/register`.
3. The backend sends digests of the invitation and of a new random ticket to `public.issue_admission_ticket`. If the invitation is usable, the ticket is valid for five minutes.
4. The backend signs the person up with Supabase Auth, passing the ticket.
5. A trigger on `auth.users` checks the 100-account limit and uses up the invitation, in the transaction that creates the account. If anything fails, both are undone and the invitation can be used again.
6. The person confirms their email address, signs in with `POST /auth/login`, and gets a profile on the first `GET /profile`.

The invitation secret is never sent to Supabase, stored or logged. Tickets are removed from Auth's records.

| Rule | Behavior |
| --- | --- |
| Limit | 100 accounts, including unverified ones and the owner's. Raising it needs a migration. |
| Outstanding invitations | Do not reserve a place. |
| Reissuing | Revokes the earlier open invitation for that address. |
| Deleting an account | Frees its place and deletes its profile, plans, workouts, own exercises and group memberships. Refused while it [owns a group](groups.md#deleting-an-owners-account). The invitation stays used, so returning needs a new one. |
| Deactivating an account | Auth's "soft delete" ends access, memberships and sign-in, but keeps the person's records. See [below](#deactivating-is-not-erasing). |
| Unverified, banned or deleted accounts | No access through the backend or the Data API, even with a token issued earlier. |

The trigger runs for every way of creating an account, so calling Supabase Auth directly does not avoid it.

## Deactivating is not erasing

Supabase Auth can remove an account in two ways. Both are refused while the account owns a group, and both free its place.

| | Delete | Deactivate (`should_soft_delete`) |
| --- | --- | --- |
| Sign-in and access | End at once, also for tokens issued earlier | The same |
| Group memberships | Deleted | Deleted. Other members no longer see the person. |
| Profile, plans, workouts, own exercises | Deleted | **Kept**, but nobody can reach them through the app or the Data API |
| Record of joined and removed groups | Deleted. Uses of an invitation stay counted. | **Kept**, so that the same rules apply if the account is ever restored |
| Auth's own record | Deleted | **Kept**, with the email address replaced by a hash and the password cleared |
| App invitation, including the email address | **Kept** | **Kept** |

Deactivating is therefore not enough for someone who asks for their data to be erased. Even a full delete leaves the address in the app invitation. There is no erasure procedure yet; one needs to be decided before real people join.

## Issue and revoke invitations (local)

With the local stack running, from the repository root:

```sh
python scripts/invitations.py issue person@example.test
python scripts/invitations.py revoke person@example.test
```

The owner's own account is created the same way and counts towards the limit. There is no hosted procedure yet; it needs separate approval.

## API

| Route | Answers |
| --- | --- |
| `POST /auth/register` | Always the same 202. The outcome is only visible by email. |
| `POST /auth/resend-confirmation` | Always the same 202. |
| `POST /auth/login` | An access token, or one 401 for every kind of rejection. |
| `GET /profile`, `PATCH /profile` | The signed-in user's own profile: display name, time zone, weight unit, distance unit. |

They can also answer 422 for malformed input, 429 over a limit and 503 when Supabase is unavailable or not configured.

Refreshing a session, signing out, password recovery and changing an email address are not offered yet. A session ends when its access token expires.

## Privacy

For well-formed requests, the backend's status, body, headers and limits are the same whether or not an address has an account. Tests compare confirmed, unconfirmed, invited, revoked and unknown addresses until the limit is reached.

Registration and resending answer before anything is looked up. Every sign-in takes at least `LOGIN_MIN_SECONDS`. Medians of 20 requests per address type, measured over HTTP on a local machine on 2026-12-30:

| Route | Fastest type | Slowest type |
| --- | --- | --- |
| `/auth/register` | 2.9 ms | 3.2 ms |
| `/auth/resend-confirmation` | 2.8 ms | 3.1 ms |
| `/auth/login` | 503.4 ms | 503.8 ms |

To measure again: `TIMING_SAMPLES=20 python scripts/local_db.py test -s -k timing`. The figures do not cover a heavily loaded server. If Auth takes longer than the minimum, sign-in timing can reveal a difference again.

### Known exposure: issue #22

**Anyone with the publishable key can call Supabase Auth directly and find out whether an address has an account.** The key is public by design, and the backend cannot prevent this. Sign-up, one-time codes, magic links, recovery, resending and email changes all answer differently, and so does sign-in timing. Regression tests record the current status-code differences.

The product owner accepted this for Sprint 1 local development only. It is not accepted for release, and nothing here is a privacy claim for production.

## Limits to know about

- Request limits are held in memory: they apply per process and restart with it. Registration and resending share 5 per address and 20 per client each hour. Sign-in allows 10 per address and client, and 60 per client, every 5 minutes.
- The client is the connecting IP address. Behind a proxy, configure the server to trust that proxy's forwarded address, or everyone shares one allowance.
- Anyone can use up an address's hourly registration allowance and so delay its owner.
- Supabase applies its own limits, and sees every request as coming from the backend. When they are reached, sign-in answers 503, and registration or resending fails without telling the user.
- Registration work is lost if the process is killed. The person can try again with the same invitation, or ask for the confirmation email again.
- Auth reports a rejected sign-up as a generic error. The reason is in the database log: `WB001` limit reached, `WB002` ticket not usable, `WB003` wrong transaction isolation. Other codes are real failures.
- Tokens must be signed with ES256 or RS256. A project that still signs with a shared secret has to move to signing keys first.
