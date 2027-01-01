# Groups and invitations

How private groups work and what protects them. Implements issue #14. It has been applied only to local and CI databases. Sharing workouts with a group comes later: for now, a group is a name and its members.

## Rules

| Subject | Rule |
| --- | --- |
| Creating | The creator becomes owner and member in one step. People can be in several groups. |
| Owner | One per group, always a member. Only the owner invites, revokes, removes, transfers and deletes. |
| Leaving | Any member except the owner, who must transfer or delete the group first. |
| Transfer | To an existing member. The old owner stays as a member. |
| Deleting a group | Deletes its memberships and invitations. Workouts are not affected. |
| Deleting an account | Refused while it owns a group. Otherwise ends its memberships, also when Auth only [deactivates](accounts.md#deactivating-is-not-erasing) the account. See [below](#deleting-an-owners-account). |
| What members see | Each other's display name, join time and who is the owner. No account ids, email addresses or other profile details. |

A group you are not in looks the same as one that does not exist.

## Invitations

- One invitation has a 12-character code and a separate link secret. They share its expiry, uses and revocation.
- It lasts seven days and lets 10 different people join by default. The owner can choose 1 to 100.
- The code and link secret are shown once. The database keeps only SHA-256 digests, and neither secret is logged.
- Codes ignore case, spaces and hyphens. They never contain I, L, O or U, and a typed I, L or O is read as 1, 1 or 0.
- Someone who is already a member spends no use, so repeating a request is safe.
- Unknown, expired, revoked, used-up and barred invitations all get the same answer.

**After a removal,** that person needs an invitation issued later. Earlier ones stop working for them, by code and by link, and are not charged a use. Other people and other groups are not affected. The rule applies to the account, so it does not recognize someone who returns with a new account.

**After leaving voluntarily,** a person can use the same invitation again while it is valid, without spending another use. They get a new membership, and nothing tied to the earlier one returns. An expired or revoked invitation does not work for them either.

**Acting on an old membership does nothing.** If someone leaves and returns, removing or choosing their earlier membership has no effect on the current one.

## Deleting an owner's account

An account cannot be deleted while it owns a group, even if nobody else is in it. The owner first decides about **each** group:

1. List them with `GET /groups` and look for `is_owner`.
2. Either choose another member from `GET /groups/{group_id}/members` and transfer the group to them, or delete the group.
3. When no owned group is left, the account can be deleted.

Nothing picks a new owner or deletes a group automatically. A refused deletion changes nothing, and can be repeated once the groups are resolved.

The database enforces this for every way of deleting an account, including Supabase's dashboard and admin API, and for accounts that Auth only deactivates. Auth reports the refusal as a general error (status 500), so whoever runs the deletion should check for owned groups first. There is no route for people to delete their own account yet.

## API

All routes need an access token from a verified account.

| Route | Does |
| --- | --- |
| `GET /groups`, `POST /groups` | List your groups, or create one. Send your own `id` to make a repeat safe. |
| `DELETE /groups/{group_id}` | Delete a group |
| `GET /groups/{group_id}/members` | List members |
| `DELETE /groups/{group_id}/members/me` | Leave |
| `DELETE /groups/{group_id}/members/{membership_id}` | Remove a member |
| `POST /groups/{group_id}/transfer` | Make another member the owner |
| `GET`, `POST /groups/{group_id}/invitations` | List invitations without their secrets, or create one |
| `DELETE /groups/{group_id}/invitations/{invitation_id}` | Revoke an invitation |
| `POST /groups/join` | Join with a `code` or a `link_secret` |

## How it is enforced

Clients cannot read or write the group tables. Each operation is a database function that checks the caller, locks the group and makes the whole change in one transaction. The backend calls these functions with the user's own token, so calling them directly gives no extra access.

**Owners are protected** by a foreign key that refuses to delete their account, and by a trigger on `auth.users` for accounts that are only deactivated. That trigger also ends the person's memberships. Creating, joining and transferring lock the account of the person who becomes member or owner, so none of them can overlap its deletion.

**Old snapshots are refused.** These rules need the default isolation level, `read committed`, which the Data API and Auth use. At a stricter level, a transaction could act on what it saw before someone else's change. The group functions and the trigger refuse to run there (error `WB003`). Full deletion is safe at every level, because the foreign key always checks current data.

**Guessing is limited** to 10 attempts per account in 15 minutes, successful ones included. The database counts them, so direct calls are counted too.

**Joining takes two calls:** `join_group` returns nothing, and `join_group_result` reports the outcome. A direct caller can make the Data API fail after a function has run, which undoes the count, while the error message still shows the function's result. An outcome that can only be read after it is saved cannot be learned without being counted. Keep it that way when changing these functions.

## Limits to know about

- There is no route to rename a group yet.
- There is no limit on how many groups or invitations a person can create.
- Expired and revoked invitations stay in the database until the group is deleted.
