# Art of Seattle Instagram cloud publisher

Small GitHub Actions publisher for the existing @artofseattleguide account. The GitHub Actions variable PUBLISHING_ENABLED controls live publishing. The channel is checked before every send.

## Preview without publishing

While posting is off, Monday and Thursday previews appear in the Actions run summary. Select **preview-next** for a fresh preview anytime. The preview checks the feed at the actual time of the run and selects events for the upcoming posting date. It never loads Buffer credentials, creates a post or marks an event as used. Live posting checks the latest feed again.

## Data path

The publisher reads only `https://artofseattle.com/instagram-feed.json`, generated from the current Art of Seattle source records. Expected public feed shape:

```json
{
  "schemaVersion": 1,
  "account": "artofseattleguide",
  "generatedAt": "2026-11-16T18:00:00Z",
  "sourceRepository": "strepper/art-of-seattle-refresh",
  "events": [
    {
      "id": "stable-event-id",
      "title": "Official title",
      "kind": "event",
      "eventDate": "2026-11-19",
      "venue": "Official venue name",
      "sourceUrl": "https://venue.example/events/official-page",
      "dateLabel": "Thursday, November 19, 2026"
    }
  ]
}
```

Exhibitions use `kind: "exhibition"`, `startDate`, and `endDate`. The site exporter keeps its fact-check freshness records internal and emits only eligible current public facts. The feed should omit recurrence-derived dates and entries without an official source. The publisher accepts feed builds no older than 48 hours. On Mondays it considers upcoming events in the next seven days; Thursdays, in the next four days. If no dated event qualifies, it may use an exhibition explicitly active on the post date. It checks at most six official pages, requiring the title, venue, and exact year/date in current visible text or JSON-LD. It rejects pages that indicate cancellation or postponement, while ignoring script bundles. Candidate skips retain only the public event ID and a short generic reason. It does not add hours, admission, or image claims.

Each post uses the original text-and-shape 1080×1350 PNG renderer copied from the local approved setup. The card has a unique content-hash filename. The workflow first commits the card and prepared intent, then pins its raw GitHub URL to that immutable commit SHA and commits the pinned URL before making any Buffer mutation. It fetches the public card back and checks its PNG signature and content hash. It then records the Buffer result in the same state file. The public state contains only the event facts and post result; it does not contain the site's private fact-check date records.

## Safety controls

- Target is hard-coded to `artofseattleguide`; live Buffer channel lookup must match configured organization and channel IDs, service `instagram`, exact channel username, and Instagram profile URL. Disconnected, locked, or paused channels stop the run.
- `PUBLISHING_ENABLED` must be set to the repository variable `true`; it is absent/false by default. API access uses the `BUFFER_API_KEY` Actions secret and organization/channel ID repository variables. The account-based Buffer key is never written or logged.
- Scheduled triggers cover 10:30 Pacific preparation and a later status check after publication in both DST states. Buffer receives an 11:00 Pacific custom due time when the action starts before then; a delayed run can schedule up to two hours after 11:00 on that same day. Later triggers read back the same slot without creating another post. It does not catch up on another date. Once a slot is prepared, skipped, held, scheduled, sent, or uncertain, it cannot be reused. GitHub timing is best-effort.
- One job runs at a time. The code holds a new post when that Pacific day already has one, caps publishing to two posts in a Pacific week, suppresses an event identity/date for 28 days, and reconciles exact caption and due-time matches before create.
- Each enabled run reads Buffer status for stored post IDs, checking exact caption and channel. A post is marked `sent` only when Buffer reports `sent` and returns an Instagram post permalink; without that permalink, it remains `sent_unverified`. Scheduled status never implies a live Instagram post.
- A network timeout after `createPost` is uncertain. The publisher performs read-only reconciliation and never retries the mutation. It records held/uncertain failures. Buffer GraphQL errors are inspected even when HTTP status is 200. It does not retry 429 or mutation errors.
- The workflow dispatch default is read-only `dry-run`. It accepts optional `as_of` for a simulated slot and writes the selection, caption, alt text, and render result to the run summary; this timestamp is available only in dry-run mode. Dry-run does not require credentials and never writes files. `check-access` is read-only.

## One-time setup after review

1. Connect only the existing Instagram Business/Creator account through Buffer's **Instagram → Professional → Connect to Instagram** route. A Facebook Page is not required. Confirm the channel shown is `@artofseattleguide`.
2. Create one Buffer API key in Buffer Settings → API. Store it as repository Actions secret `BUFFER_API_KEY`; set `BUFFER_ORGANIZATION_ID` and `BUFFER_CHANNEL_ID` as repository variables.
3. Run workflow dispatch `check-access`. If both Buffer ID variables are empty, it searches at most five organizations without printing unrelated names and returns only a unique healthy `@artofseattleguide` Instagram match. Save the returned organization and channel IDs as repository variables. If only one ID is set, or a configured ID is wrong, discovery stops instead of choosing a replacement.
4. With both IDs configured and read-only verification succeeding, set `PUBLISHING_ENABLED=true`. Scott has already authorized activation after the identity check; no additional approval step is needed.

## Local verification

Requires Python 3.12 and Pillow 12.1.0.

```sh
python -m unittest -v test_publisher.py
python publisher.py dry-run --events /path/to/feed-fixture.json --state /tmp/posting-state.json --now 2026-11-16T18:30:00Z
```

Posts queued manually before activation can be reserved in slotStates with origin buffer_queue and status scheduled. A reserved date cannot trigger a second post. With configured IDs, check-access verifies the queue without logging its contents. Status sync links a reservation to one post with matching channel, time and caption and checks its publication thereafter.

The test fixture dates are synthetic and are not live posting instructions. Do not run `publish` locally or add real credentials to files.
