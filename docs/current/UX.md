# UX

## Android (local build)

The Android studio uses login and password without a MAX account. The two
versioned choices precede uploads. The user selects a picture and writes one
brief, then submits a photo edit or opens a video checkout. The browser never
grants access. Return to «Мои работы» to see the signed payment outcome,
download the result, manage photo packages or withdraw consent. Offline edits
do not require an account or an upload.

## Product flow

The primary MAX flow is intentionally compact:

1. `/start` shows the complete main menu with examples, a direct paperclip
   upload instruction, «Мои работы» and legal links. It does not show an upload
   callback button because MAX cannot open the attachment picker from it.
2. The user may attach the first source directly from the main screen and may
   add exactly one more before entering the instruction. When one MAX message
   contains two image attachments and a caption, their attachment order is
   preserved, both images are stored before generation starts, and the caption
   is used as the single unchanged prompt. More than two attachments are rejected
   explicitly; a failed second-image download never falls back to one-image
   generation.
3. Ravuna produces one watermarked preview with direct actions.
4. User corrects/repeats, opens works, or requests the original.
5. If no original entitlement exists, Ravuna shows the three 49/490/1990 ₽ options
   screen and creates/reuses its exact target-scoped PaymentIntent.
6. “Купить за … ₽” opens Ravuna's opaque short URL and then Robokassa directly;
   there is no second link screen and no long URL in message text.
7. ResultURL remains the only payment confirmation. Browser return either shows
   “Проверяем оплату…” or resumes the exact confirmed purchase context.

If a new photo and prompt arrive with no edits available, Ravuna stores them as
a pending request and shows that photo with an exhausted-balance notice plus the
same package block. The source-only request stays out of «Моих работ» until its
processing succeeds. Payment and post-payment processing remain bound to that
pending request; a previous or latest completed work is never used as fallback.

## AI refusals

For a confirmed refusal MAX explains the reason in Russian and suggests a
different photo or description. Use only a specific reason supplied by the
provider, never infer it from the customer's prompt or photo. If no reason
is given, say so. Do not display raw errors, diagnostics or echoed input.
An unsuccessful photo edit does not consume an edit. For a paid video the
notification and order status show the same explanation and explain the
full refund review without requesting a second payment. Technical failures
remain separate from refusals.

## Single-screen shell

For the unified photo/video rollout, one screen has two independent actions:
“Принимаю оферту” and “Даю согласие на обработку ПДн”. The policy is a
reference, not a third action. A completed step is not asked again for the
same revision; switching between scopes already covered by the consent does
not invalidate it. Limiting the video audience does not change the ordinary
photo path for other clients. For video: choose a scenario,
attach one photo, send one brief (scene and optional audio), then pay 199 ₽.
There is no subject, rights, audio or format questionnaire. The upload
instruction reminds the buyer to have rights. The server checks the current
consent and sale authorization without asking for a photo classification.

- With `MAX_SINGLE_SCREEN_UI_ENABLED=true`, each MAX dialog has one bot-owned
  active UI message. Menu callbacks replace its text, media and keyboard with
  `notify=false`; they do not append a new menu message.
- The active message id, logical screen, compact JSON context and monotonically
  increasing UI revision are stored in `active_ui_sessions`.
- Callback payloads carry the revision. A callback from an older message or
  revision receives a short state-changed notification and has no product side
  effects.
- If MAX cannot edit the active message, Ravuna sends exactly one replacement,
  adopts its id and then attempts to delete only the previous bot-owned message.
  User photos, prompts and messages are never deleted.
- A new user photo, prompt, correction or source retires and deletes the previous
  bot UI screen. Ravuna sends one new progress/status message below that user
  input and stores it as the active message; the user message itself is never
  deleted.
- A completed asynchronous edit updates the UI only while its processing
  revision is current. Otherwise the result remains available in «Моих работах»
  and a short service notification may be sent.
- Callback-only navigation from a result, including correction, another photo,
  works, rating, feedback, referral and legal screens, continues in-place on the
  active UI message, except gallery pages/opened works which always replace it
  with a fresh image message for MAX iOS. If MAX cannot change the message type safely, Ravuna sends
  one replacement and deletes the previous bot UI message.
- A finished preview is posted as a native image message for fullscreen/download;
  only after that POST succeeds does Ravuna delete the processing screen and adopt
  the preview as the sole active UI screen.
- An original file is a delivered user artifact and may remain in chat history.
  The watermarked result/menu is still disposable UI: after delivery Ravuna
  replaces it with one confirmation/actions screen below the file, and subsequent
  callbacks reuse that single active screen.

## Start state

- Show the complete welcome text and main-menu keyboard; `/start` and
  `bot_started` do not enter the photo-waiting state.
- An explicit `/start`, start text or `bot_started`/deeplink retires the previous
  active bot screen and sends a new complete start screen below the user action.
  Callback navigation then continues to edit that new screen in place.
- The main screen tells the user to attach a photo through the paperclip and
  accepts that photo without a preliminary callback. It keeps «Мои работы»,
  public-offer and personal-data links, but has no misleading upload button.
- “📷 Другое фото” enters the photo-waiting state and shows the paperclip
  instruction, the existing public-offer and personal-data links plus
  “← Назад”. The screen reminds the user that one edit accepts up to two photos,
  requires the right to use them and sends them to the configured AI provider
  only for processing.
- “← Назад” clears the transient upload state and restores the complete main
  menu in place without calling an image provider.
- Caption and photo in one message are supported.
- Do not add a separate “Фото принято” screen when the caption is sufficient.
- Invalid or unsupported media receives a concrete recovery instruction.
- `/start` clears stale dialog binding but not gallery/payment history.
- The main screen always reads both current balances from SQLite and shows
  `Ваш баланс:`, `⚡ Обработки: N` and
  `🖼 Оригиналы без водяного знака: M`. It does not use dialog/session cache.
  At zero edits it also shows the exhausted-balance explanation and direct
  package purchase buttons; stale upload state cannot call the image provider.

## Source input

- One edit accepts one or two source images and consumes one edit after normal
  successful processing and delivery.
- After the first source, Ravuna offers “Продолжить с одной фотографией” and
  “Добавить вторую фотографию”. A third source is rejected with
  “Можно использовать максимум 2 фотографии”.
- When two sources arrive in one message without a caption, Ravuna confirms that
  both photos were received and asks only for the instruction; it never offers
  to add a second photo that is already stored. The same confirmation is used
  when the second source arrives in a later message.
- The provider receives the unchanged prompt followed by source image 1 and,
  when present, source image 2. Ravuna does not infer semantic roles for them.
- Both private sources and their lineage survive a zero-balance pending request
  and exact post-payment resume; unfinished sources do not appear in works.

## Result state

- Send the preview once.
- Keep copy short: result plus actions.
- Primary action depends on entitlement/allowance state.
- “Исправить” must explain in one response what to type, with short examples.
- When no edits remain, do not invite correction; offer the existing package.
- A clear correction asking to remove Ravuna's own «ОБРАЗЕЦ»/watermark or to
  obtain the original never calls the image provider or changes the edit
  balance. Ravuna explains that the mark belongs only to the preview and offers
  the existing original action; without an available original entitlement it
  opens the existing target-scoped package flow. Requests to remove unrelated
  text from the customer's source remain normal edits.
- Every callback must produce visible feedback or a clear unavailable message.
- The temporary processing message gives an estimate of 20–30 seconds and says
  the result will arrive automatically in the same chat.
  A finished watermarked preview is sent as a
  new native image message, adopted as the active UI message, and only then is
  the processing message deleted. Subsequent callback navigation continues
  edit-in-place. The result card leads with the original action, groups
  “✏️ Исправить” and “📷 Другое фото” in one row, then shows the referral CTA.
  Referral copy follows the enabled program version; V2 rewards +4 edits/+2
  originals after a new invitee's first delivered edit. With V2 OFF, existing V1
  remains +2 edits only. “📷 Другое фото” reuses the existing source upload flow.
- The result screen retains “⭐ Оценить” and the existing 1–5 ratings.
- A centralized UI shell adds “💬 Поделиться мнением” as a separate
  keyboard row on main/purchase/zero-balance, upload, ready result, works,
  opened work and ideas/category screens. Existing actions and their grouping
  stay unchanged. The feedback row precedes “← Назад”, which always remains
  the last navigation row; without Back, feedback is the last row.
  Secondary work actions deliberately omit this CTA to keep deep
  navigation focused; feedback is available on the opened work instead.
  It is also absent from processing, technical errors, rating forms and the
  feedback flow itself.
- Feedback works without a photograph. The text-only form is:
  “💬 Поделитесь мнением о Ravuna” / “Что вам понравилось, что можно улучшить
  или чего вам не хватает?” / “Можно написать о проблеме, предложить идею или
  новую возможность. Команда Ravuna читает все сообщения.”
- Save exact user text (up to 4000 characters), internal user, UTC timestamp,
  source screen and optional owned work/version context. No image downloads or
  provider calls occur. Historical ratings/comments remain available.
- After saving: “Спасибо! Команда Ravuna получила ваше сообщение 🙌”. Additional
  text stays in feedback until Back/start, and cannot become a paid correction.
  Pending photo/instruction state is retained while collecting feedback.
- Feedback context survives restart and acknowledgement failure; event replay
  cannot duplicate the record or charge an edit. Public copy uses “сервис Ravuna”
  / “команда Ravuna”, without naming an individual operator.

## Three-result works list

- «Мои работы» shows at most three latest succeeded **results**, not three source
  works. Corrections/repeats each occupy one slot. Order is successful completion
  time (legacy gallery creation fallback), then stable attempt/legacy-result key
  descending. Retained attempt chronology survives gallery-row cleanup. Opening,
  favouriting and choosing current-best never reorder the list. Failed/in-flight
  attempts cannot evict a successful result. Missing/deleted results never revive
  older history. A missing preview is omitted after selecting the latest three.
- The screen says «До 3 последних готовых результатов. Выберите фотографию.»
  There are no page arrows, page numbers, version counters or history labels.
  An opened result shows its date/status and the existing original, correction,
  repeat, referral and feedback actions. Source order/selected parent is unchanged.
- A contact sheet has one to three real tiles and no placeholders. Each tile has
  a contrasting number badge, and the
  matching buttons are labelled “Открыть N”. A true clickable tile gallery would
  require a separate MAX mini-app and is not simulated by the bot image.
- Page identity includes user/chat, page, ordered item/version ids, preview
  revision and layout. Every gallery page and opened work sends a fresh native
  image message to avoid stale attachment caching on MAX iOS, adopts it and only
  then deletes the previous bot UI message. A failed image POST keeps the old UI revision/keyboard usable
  for retry. A failed delete attempts to clear the old keyboard; message/revision
  guards reject any remaining stale callbacks. Gallery navigation is serialized
  so simultaneous taps cannot create two active screens.
- MAX no longer offers a version-history screen or navigation. Opening a work
  exposes the selected ready version's existing correction, repeat and original
  actions directly. Versions, lineage, current-best selection and balances are
  retained. Legacy history/previous/next/version callbacks return only to the
  user's currently owned visible result (or their works list); supplied legacy
  version IDs never select another work/version. Old page requests render the
  same single screen. Financially protected older files are not extra history
  tiles: existing owned payment-return/original-delivery paths retain exact targets.

## Payment state

For an unprocessed pending photo, prefix the package language with:

```text
У вас закончились обработки.

Чтобы обработать эту фотографию, приобретите пакет Ravuna.
```

Use exactly the product language on every purchase, zero-balance, continuation,
pending-edit, result and opened-work paywall:

```text
Выберите вариант:

⚡ 2 обработки + 1 оригинал — 49 ₽

✨ 22 обработки + 11 оригиналов — 490 ₽

💎 100 обработок + 50 оригиналов — 1990 ₽

Разовая покупка. Автосписаний и подписки нет.

После подтверждения оплаты баланс обновится автоматически в течение нескольких секунд.
```

Buttons are `Купить за 49 ₽`, `Купить за 490 ₽`, `Купить за 1990 ₽`.
Existing small/large callback actions are unchanged; the new actions use
`package:buy:medium` / `package:offer:medium`. The positive-balance main menu
adds `💳 Купить обработки`, which opens the same three-option selector without
creating an invoice. Repeat purchases stack with remaining paid/free balances.

Selecting an offer binds checkout to that exact package. A refreshed link
must render the same price and package; it must never fall back to the 49 ₽
package or to another photo/request.

An ordinary purchase/zero-balance screen does not include “Проверить оплату”.
The action appears only in the context of an already-created pending checkout.
It reads only the owned Ravuna order and current credit/entitlement ledgers. A confirmed order
shows current balances; a pending order explains that Robokassa has not yet
confirmed it and offers the same checkout; an expired link offers the existing
owner-verified refresh flow. The button never grants, delivers or treats a
browser return as payment confirmation.

On a failed browser/MAX payment return with a reusable checkout, show:

```text
Оплата не завершена

Если приложение банка не открылось или оплата прервалась, попробуйте ещё раз или выберите другой способ оплаты.
```

Rows: “💳 Попробовать оплатить ещё раз” (same invoice),
“✅ Проверить оплату”, “← Назад”. An expired checkout instead offers the existing
“Обновить ссылку на оплату” owner-verified flow. Do not claim a bank decline or
lack of funds from a failure return. A late failure return for a confirmed
purchase resumes its existing context rather than inviting another payment.

All three options use the same short mobile-safe labels and explicit compositions
above. Ordinary selection never includes “Проверить оплату”; an existing pending
checkout retains that action. The 490 ₽ preparation is not production activation.

Do not call the package “generations”. Only server ResultURL confirms payment.
Close the payment window to resume the same MAX chat; the plain HTTPS link
is optional. Never force a browser redirect to a start payload. An explicit
order recovery link may still prompt for Start, depending on the MAX client.

If a 30-minute short checkout link has expired, the browser page says:
“Ссылка на оплату устарела. Обновить её можно в Ravuna” and offers a return to
MAX. The browser does not create a replacement order. After the return, Ravuna
verifies the MAX owner and replaces the payment screen with one fresh,
purpose-scoped link. “Повторить оплату” and reopening a package screen must
never reuse a `pending` order whose `expires_at` has passed.

## Post-payment state

- When its checkout is still active, a confirmed original purchase delivers the original for the
  exact selected version; a processing purchase resumes the exact durable
  pending prompt and one or two source images.
- If another screen is active or busy, leave it intact and send balances
  separately with explicit recovery for a version or saved request.
- Show current edit/original balances briefly.
- Do not force a return through “Мои работы” to obtain the paid original.
- Repeated download of an already unlocked version remains understandable and
  does not create a second charge.

## Referrals and attribution

- Each user receives one random opaque 10–20 character referral code. Share
  links use the configured `MAX_BOT_URL` and a `ref_<code>` start payload.
- V1 (default while `REFERRAL_V2_ENABLED=false`) keeps the watermarked preview and provides two MAX
  `clipboard` buttons: one copies the complete Unicode invitation and one copies
  only the referral URL. It does not use the unstable `:share` browser flow,
  expose original media or invite the owner to open their own referral link.
- The first valid referrer is retained only for a previously unused account.
  Self-referrals, existing users and duplicate/concurrent rewards are rejected.
- A relationship snapshots program version at its first valid registration.
  Historical V1 relationships/rewards remain +2 edits / 0 originals; never upgrade
  a historical grant or switch a pending V1 relationship to V2 retroactively.
- Under V2, an ordinary new account still receives exactly 2 edits / 0 originals.
  A new authenticated MAX account using a valid opaque referral code receives
  2 edits TOTAL plus 1 original in the same registration transaction. Each first
  delivered edit gives its inviter +4 edits / +2 originals atomically. There is
  no invitation count or promotion balance ceiling (100 qualified friends means
  +400 edits / +200 originals, independent of the inviter's existing balance).
- V2 adds an informational block and separate
  `🎁 Пригласить друга — получить 4 обработки и 2 оригинала` button on the main
  menu including zero balance, result and opened-work actions. It does not add
  promotional blocks to photo intake, processing or every purchase screen.
- V2's text-only screen works without any uploaded/selected photo:
  `🎁 Подарите другу готовую фотографию!` / `Ваш друг получит 2 бесплатные обработки
  и 1 оригинал без водяного знака.` / `После первой успешной обработки друга вы
  получите 4 обработки и 2 оригинала.` / `Приглашайте сколько угодно друзей!`
  It shows the personal existing MAX referral URL, clipboard invitation explaining
  both parties' rewards, optional URL-only clipboard, actual balances and Back.
  Back returns to the owned work if one was selected, otherwise main menu. The
  service does not automatically forward invitations or send messages as the user.
- `REFERRAL_PROMO_GRANTS_ENABLED=false` pauses NEW V1/V2 registrations/rewards,
  not existing balances, original rights, payments or generation. V2 UI explicitly
  says new bonuses are paused instead of promising unavailable rewards. Turning
  V2 OFF also prevents V2 inviter grants; already issued V2 originals remain usable.
- Original delivery uses the same confirmed-send reservation/commit contract:
  failed delivery releases the right, successful redelivery of an unlocked
  version consumes no additional right and never creates an unnecessary checkout.
- Allowlisted start sources are MAX channel, site, VK, OK, partner and campaign
  payloads. First-touch attribution is immutable; analytics stores event/source
  metadata but no prompts or images.
- The private operator command `python -m app.main growth-status --days 30
  --format human` reports starts, first edits, payments, conversion, shares and
  referral rewards without personal data.
- Its weekly output includes the owner-excluded referral ledger section. The
  standalone `scripts/ravuna referral-report --days 7 --format human|json` reads
  only `mode=ro/query_only` SQLite and does not initialize/migrate the database.
  Actual sending of an invitation is NOT MEASURABLE. D+1/7/14 uses server-received
  authenticated event activity on fully aged Samara calendar days. Legacy
  registration timestamps/consumption without provenance remain NOT MEASURABLE.

## Buttons and stale state

- Every nested menu, including the upload instruction, ends with “← Назад”;
  only the main menu may omit it.
- Back restores the previous logical work/version/list screen, preserves the
  selected preview and never starts processing, debits an edit or creates a
  PaymentIntent.
- Back from correction/photo input clears the corresponding transient state.
- The keyboard that triggers a transition is deactivated where MAX permits it;
  callbacks from older keyboards return a visible “state changed” reply without
  removing the current keyboard.
- Double taps on payment actions reuse an applicable pending intent/order rather
  than creating confusing parallel purchase prompts.
- Observe-only mode always returns a temporary-unavailability message.
- No callback may fail silently.

## Language

- Active brand: Ravuna.
- Say “обработка”, not “генерация”, in user-facing copy.
- Sell the photo result, not the model/provider.
- One message has one purpose; do not repeat prior explanations.
- Never expose technical prompts, provider names, IDs, paths or internal status.

## Regression routing

Run `python scripts/test_fast.py max` for scoped MAX changes. Add named application
tests for exact callback/state behavior. Real MAX walkthrough is T4 and requires
explicit authorization.
