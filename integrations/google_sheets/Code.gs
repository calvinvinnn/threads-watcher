/**
 * Threads Lead Watcher — Google Sheets Mini-CRM & Telegram 1-Tap Webhook
 *
 * Script Properties (Project Settings -> Script Properties):
 *   - WEBHOOK_SECRET     : strong random string (matches GitHub Secret SHEETS_WEBHOOK_SECRET)
 *   - TELEGRAM_BOT_TOKEN : florist Telegram bot token (for 1-tap buttons, /paid, & receipt OCR)
 *   - TELEGRAM_CHAT_ID   : florist Telegram group chat ID (restricts bot actions to your group)
 *   - WEB_APP_URL        : your deployed Web App URL (used once by registerTelegramWebhook())
 *   - GEMINI_API_KEY     : Google AI Studio key (optional; enables bukti transfer photo -> Paid OCR)
 *   - GEMINI_MODEL       : optional override (defaults to gemini-3.5-flash-lite)
 *
 * Updating an existing deployment:
 *   Deploy -> Manage deployments -> Edit (pencil) -> Version: New version -> Deploy
 *   (keeps the exact same Web App URL so you don't need to edit GitHub Secrets!)
 */

const DEFAULT_GEMINI_MODEL = 'gemini-3.5-flash-lite';

const LEADS_SHEET = 'Leads';
const ATTRIBUTION_SHEET = 'Attribution';
const HEALTH_SHEET = 'SystemHealth';

const LEADS_HEADERS = [
  'lead_id',
  'detected_at_wib',
  'post_url',
  'post_snippet',
  'keyword_source',
  'category',
  'area_detected',
  'urgency_tier',
  'confidence',
  'reason',
  'status',
  'first_reply_at',
  'reply_latency_mins',
  'order_value_rp',
  'notes',
];

const HEALTH_HEADERS = [
  'checked_at_wib',
  'source',
  'status',
  'details',
];

const STATUS_OPTIONS = [
  'New',
  'Contacted',
  'Quoted',
  'Paid',
  'Lost',
  'False Positive',
];

function onOpen() {
  SpreadsheetApp.getUi()
    .createMenu('Threads CRM')
    .addItem('Setup / Repair Tabs & Formulas', 'setupSheet')
    .addItem('Register Telegram Webhook', 'registerTelegramWebhook')
    .addToUi();
}

/**
 * One-time helper: connects Telegram buttons & /paid commands to this Web App.
 * Requires Script Properties: WEBHOOK_SECRET, TELEGRAM_BOT_TOKEN, WEB_APP_URL.
 */
function registerTelegramWebhook() {
  const props = PropertiesService.getScriptProperties();
  const secret = (props.getProperty('WEBHOOK_SECRET') || '').trim();
  const botToken = (props.getProperty('TELEGRAM_BOT_TOKEN') || '').trim();
  const webAppUrl = (props.getProperty('WEB_APP_URL') || '').trim();

  if (!secret || !botToken || !webAppUrl) {
    throw new Error('Set WEBHOOK_SECRET, TELEGRAM_BOT_TOKEN, and WEB_APP_URL in Script Properties first.');
  }

  const webhookUrl = `${webAppUrl}?tg_secret=${encodeURIComponent(secret)}`;
  const res = tgApi_(botToken, 'setWebhook', {
    url: webhookUrl,
    allowed_updates: ['message', 'callback_query'],
  });
  Logger.log('setWebhook response: ' + JSON.stringify(res));

  // Register /paid autocomplete in Telegram slash command menu
  const cmdRes = tgApi_(botToken, 'setMyCommands', {
    commands: [
      { command: 'paid', description: 'Catat closing: /paid @username 450k (atau reply card: /paid 450k)' },
    ],
  });
  Logger.log('setMyCommands response: ' + JSON.stringify(cmdRes));
  return res;
}

/**
 * Safely creates/repairs Leads, Attribution, and SystemHealth tabs without wiping existing data.
 */
function setupSheet() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();

  let leads = ss.getSheetByName(LEADS_SHEET);
  if (!leads) {
    leads = ss.insertSheet(LEADS_SHEET);
  }
  leads.getRange(1, 1, 1, LEADS_HEADERS.length).setValues([LEADS_HEADERS]);
  leads.setFrozenRows(1);
  leads.getRange(1, 1, 1, LEADS_HEADERS.length)
    .setFontWeight('bold')
    .setBackground('#f3f4f6');

  const statusRule = SpreadsheetApp.newDataValidation()
    .requireValueInList(STATUS_OPTIONS, true)
    .setAllowInvalid(false)
    .build();
  leads.getRange(2, 11, 999, 1).setDataValidation(statusRule);
  leads.getRange(2, 9, 999, 1).setNumberFormat('0.00');
  leads.getRange(2, 13, 999, 1).setNumberFormat('0.0');
  leads.getRange(2, 14, 999, 1).setNumberFormat('"Rp "#,##0');

  let attr = ss.getSheetByName(ATTRIBUTION_SHEET);
  if (!attr) {
    attr = ss.insertSheet(ATTRIBUTION_SHEET);
  }
  buildAttributionTab_(attr);

  let health = ss.getSheetByName(HEALTH_SHEET);
  if (!health) {
    health = ss.insertSheet(HEALTH_SHEET);
  }
  health.getRange(1, 1, 1, HEALTH_HEADERS.length).setValues([HEALTH_HEADERS]);
  health.setFrozenRows(1);
  health.getRange(1, 1, 1, HEALTH_HEADERS.length)
    .setFontWeight('bold')
    .setBackground('#f3f4f6');
}

function buildAttributionTab_(sheet) {
  sheet.clearContents();
  sheet.setFrozenRows(2);

  sheet.getRange('A1').setValue('Lead-to-Sale Attribution by Keyword Source').setFontWeight('bold');
  const kwHeaders = [
    'Keyword Source',
    'Total Leads',
    'Urgent Leads',
    'Paid Orders',
    'Conversion Rate %',
    'Total Revenue (Rp)',
    'Avg Order Value (Rp)',
    'False Positive %',
  ];
  sheet.getRange(2, 1, 1, kwHeaders.length).setValues([kwHeaders])
    .setFontWeight('bold')
    .setBackground('#e5e7eb');

  sheet.getRange('A3').setFormula('=IFERROR(SORT(UNIQUE(FILTER(Leads!E2:E, Leads!E2:E<>""))), "")');

  for (let row = 3; row <= 22; row++) {
    sheet.getRange(row, 2).setFormula(`=IF(A${row}="","",COUNTIFS(Leads!$E$2:$E,A${row}))`);
    sheet.getRange(row, 3).setFormula(`=IF(A${row}="","",COUNTIFS(Leads!$E$2:$E,A${row},Leads!$H$2:$H,"URGENT"))`);
    sheet.getRange(row, 4).setFormula(`=IF(A${row}="","",COUNTIFS(Leads!$E$2:$E,A${row},Leads!$K$2:$K,"Paid"))`);
    sheet.getRange(row, 5).setFormula(`=IF(A${row}="","",IFERROR(D${row}/B${row},0))`);
    sheet.getRange(row, 6).setFormula(`=IF(A${row}="","",SUMIFS(Leads!$N$2:$N,Leads!$E$2:$E,A${row},Leads!$K$2:$K,"Paid"))`);
    sheet.getRange(row, 7).setFormula(`=IF(A${row}="","",IFERROR(F${row}/D${row},0))`);
    sheet.getRange(row, 8).setFormula(`=IF(A${row}="","",IFERROR(COUNTIFS(Leads!$E$2:$E,A${row},Leads!$K$2:$K,"False Positive")/B${row},0))`);
  }

  sheet.getRange('A23').setValue('TOTAL').setFontWeight('bold');
  sheet.getRange('B23').setFormula('=SUM(B3:B22)').setFontWeight('bold');
  sheet.getRange('C23').setFormula('=SUM(C3:C22)').setFontWeight('bold');
  sheet.getRange('D23').setFormula('=SUM(D3:D22)').setFontWeight('bold');
  sheet.getRange('E23').setFormula('=IFERROR(D23/B23,0)').setFontWeight('bold');
  sheet.getRange('F23').setFormula('=SUM(F3:F22)').setFontWeight('bold');
  sheet.getRange('G23').setFormula('=IFERROR(F23/D23,0)').setFontWeight('bold');
  sheet.getRange('H23').setFormula('=IFERROR(COUNTIF(Leads!$K$2:$K,"False Positive")/B23,0)').setFontWeight('bold');

  sheet.getRange('A25').setValue('Summary by Area Detected').setFontWeight('bold');
  const areaHeaders = ['Area Detected', 'Total Leads', 'Urgent Leads', 'Paid Orders', 'Conversion Rate %', 'Total Revenue (Rp)'];
  sheet.getRange(26, 1, 1, areaHeaders.length).setValues([areaHeaders])
    .setFontWeight('bold')
    .setBackground('#e5e7eb');
  sheet.getRange('A27').setFormula('=IFERROR(SORT(UNIQUE(FILTER(Leads!G2:G, Leads!G2:G<>""))), "")');
  for (let row = 27; row <= 40; row++) {
    sheet.getRange(row, 2).setFormula(`=IF(A${row}="","",COUNTIFS(Leads!$G$2:$G,A${row}))`);
    sheet.getRange(row, 3).setFormula(`=IF(A${row}="","",COUNTIFS(Leads!$G$2:$G,A${row},Leads!$H$2:$H,"URGENT"))`);
    sheet.getRange(row, 4).setFormula(`=IF(A${row}="","",COUNTIFS(Leads!$G$2:$G,A${row},Leads!$K$2:$K,"Paid"))`);
    sheet.getRange(row, 5).setFormula(`=IF(A${row}="","",IFERROR(D${row}/B${row},0))`);
    sheet.getRange(row, 6).setFormula(`=IF(A${row}="","",SUMIFS(Leads!$N$2:$N,Leads!$G$2:$G,A${row},Leads!$K$2:$K,"Paid"))`);
  }

  sheet.getRange('A42').setValue('Summary by Category').setFontWeight('bold');
  const catHeaders = ['Category', 'Total Leads', 'Urgent Leads', 'Paid Orders', 'Conversion Rate %', 'Total Revenue (Rp)'];
  sheet.getRange(43, 1, 1, catHeaders.length).setValues([catHeaders])
    .setFontWeight('bold')
    .setBackground('#e5e7eb');
  sheet.getRange('A44').setFormula('=IFERROR(SORT(UNIQUE(FILTER(Leads!F2:F, Leads!F2:F<>""))), "")');
  for (let row = 44; row <= 52; row++) {
    sheet.getRange(row, 2).setFormula(`=IF(A${row}="","",COUNTIFS(Leads!$F$2:$F,A${row}))`);
    sheet.getRange(row, 3).setFormula(`=IF(A${row}="","",COUNTIFS(Leads!$F$2:$F,A${row},Leads!$H$2:$H,"URGENT"))`);
    sheet.getRange(row, 4).setFormula(`=IF(A${row}="","",COUNTIFS(Leads!$F$2:$F,A${row},Leads!$K$2:$K,"Paid"))`);
    sheet.getRange(row, 5).setFormula(`=IF(A${row}="","",IFERROR(D${row}/B${row},0))`);
    sheet.getRange(row, 6).setFormula(`=IF(A${row}="","",SUMIFS(Leads!$N$2:$N,Leads!$F$2:$F,A${row},Leads!$K$2:$K,"Paid"))`);
  }

  sheet.getRange('E3:E23').setNumberFormat('0.0%');
  sheet.getRange('H3:H23').setNumberFormat('0.0%');
  sheet.getRange('F3:G23').setNumberFormat('"Rp "#,##0');
  sheet.getRange('E27:E40').setNumberFormat('0.0%');
  sheet.getRange('F27:F40').setNumberFormat('"Rp "#,##0');
  sheet.getRange('E44:E52').setNumberFormat('0.0%');
  sheet.getRange('F44:F52').setNumberFormat('"Rp "#,##0');
}

function jsonResponse_(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

function nowWibFull_() {
  return Utilities.formatDate(new Date(), 'Asia/Jakarta', 'yyyy-MM-dd HH:mm');
}

function nowWibClock_() {
  return Utilities.formatDate(new Date(), 'Asia/Jakarta', 'HH:mm');
}

function tgApi_(botToken, method, payload) {
  const url = `https://api.telegram.org/bot${botToken}/${method}`;
  const resp = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    payload: JSON.stringify(payload),
    muteHttpExceptions: true,
  });
  try {
    return JSON.parse(resp.getContentText() || '{}');
  } catch (err) {
    return { ok: false, raw: resp.getContentText() };
  }
}

function actorLabel_(userObj) {
  if (!userObj) return 'admin';
  if (userObj.username) return '@' + userObj.username;
  return String(userObj.first_name || 'admin').trim();
}

function appendNote_(existing, addition) {
  const cleanOld = String(existing || '').trim();
  return cleanOld ? `${cleanOld} | ${addition}` : addition;
}

/**
 * Parses Indonesian Rupiah shorthand: "450k", "450rb", "1.5jt", "1,5jt", "450.000", "Rp 450000".
 */
function parseRupiah_(rawText) {
  const s = String(rawText || '')
    .toLowerCase()
    .replace(/rp\.?/g, '')
    .replace(/\s+/g, '')
    .trim();
  if (!s) return null;

  const jtMatch = s.match(/^(\d+(?:[.,]\d+)?)(?:jt|juta|m)$/);
  if (jtMatch) {
    const val = parseFloat(jtMatch[1].replace(',', '.'));
    return isNaN(val) || val <= 0 ? null : Math.round(val * 1000000);
  }

  const kMatch = s.match(/^(\d+(?:[.,]\d+)?)(?:k|rb|ribu)$/);
  if (kMatch) {
    const val = parseFloat(kMatch[1].replace(',', '.'));
    return isNaN(val) || val <= 0 ? null : Math.round(val * 1000);
  }

  // Plain integer with optional thousand separators (e.g. 450.000 or 450,000 or 450000)
  const digits = s.replace(/[.,]/g, '');
  if (/^\d+$/.test(digits)) {
    const val = parseInt(digits, 10);
    return val > 0 ? val : null;
  }
  return null;
}

function formatRupiah_(amount) {
  return 'Rp ' + Number(amount).toLocaleString('en-US');
}

function findLeadRowIndex_(leadsSheet, target) {
  const clean = String(target || '').trim().replace(/^@/, '').toLowerCase();
  if (!clean) return -1;
  const lastRow = leadsSheet.getLastRow();
  if (lastRow < 2) return -1;

  // Read columns A (lead_id), C (post_url), O (notes) and search newest -> oldest
  const values = leadsSheet.getRange(2, 1, lastRow - 1, 15).getValues();
  for (let i = values.length - 1; i >= 0; i--) {
    const leadId = String(values[i][0] || '').trim().toLowerCase();
    const postUrl = String(values[i][2] || '').trim().toLowerCase();
    const notes = String(values[i][14] || '').trim().toLowerCase();
    if (leadId === clean || leadId === 'th_' + clean) {
      return i + 2;
    }
    if (postUrl.indexOf('/@' + clean + '/') !== -1 || postUrl.endsWith('/@' + clean)) {
      return i + 2;
    }
    if (notes.indexOf('@' + clean) !== -1) {
      return i + 2;
    }
  }
  return -1;
}

function extractTargetFromReply_(replyMsg) {
  if (!replyMsg) return '';
  const text = String(replyMsg.text || replyMsg.caption || '');
  const idMatch = text.match(/\b(th_[A-Za-z0-9_.-]+)\b/);
  if (idMatch) return idMatch[1];
  const userMatch = text.match(/@([A-Za-z0-9_.]+)/);
  if (userMatch) return userMatch[1];
  return '';
}

function handleTelegramUpdate_(update, props) {
  const botToken = (props.getProperty('TELEGRAM_BOT_TOKEN') || '').trim();
  const allowedChatId = (props.getProperty('TELEGRAM_CHAT_ID') || '').trim();
  if (!botToken) {
    return jsonResponse_({ ok: false, error: 'TELEGRAM_BOT_TOKEN not configured' });
  }

  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let leads = ss.getSheetByName(LEADS_SHEET);
  if (!leads) {
    setupSheet();
    leads = ss.getSheetByName(LEADS_SHEET);
  }

  // 1. Inline button taps (✋ Claim / DM, 💰 Paid, ❌ Lost, ❌ Spam)
  if (update.callback_query) {
    const cq = update.callback_query;
    const msg = cq.message || {};
    const chatId = String((msg.chat && msg.chat.id) || '');
    if (allowedChatId && chatId !== allowedChatId) {
      return jsonResponse_({ ok: true, ignored: 'chat_mismatch' });
    }

    const data = String(cq.data || '');
    const colonIdx = data.indexOf(':');
    const action = colonIdx >= 0 ? data.slice(0, colonIdx) : data;
    const leadId = colonIdx >= 0 ? data.slice(colonIdx + 1) : '';
    const actor = actorLabel_(cq.from);
    const clock = nowWibClock_();

    if (action === 'noop') {
      tgApi_(botToken, 'answerCallbackQuery', { callback_query_id: cq.id, text: 'Sudah tercatat 👍' });
      return jsonResponse_({ ok: true });
    }

    if (action === 'paid') {
      const cardTarget = extractTargetFromReply_(msg);
      const userHint = cardTarget && !cardTarget.startsWith('th_') ? ` (@${cardTarget})` : '';
      const promptRes = tgApi_(botToken, 'sendMessage', {
        chat_id: chatId,
        reply_to_message_id: msg.message_id,
        parse_mode: 'HTML',
        text: `${actor} Nominal closing untuk <code>${leadId}</code>${userHint}?`,
        reply_markup: {
          force_reply: true,
          selective: true,
          input_field_placeholder: 'Contoh: 450k atau 1.5jt',
        },
      });
      if (promptRes && promptRes.ok && promptRes.result && promptRes.result.message_id) {
        CacheService.getScriptCache().put(
          'paid_prompt_' + promptRes.result.message_id,
          JSON.stringify({ leadId: leadId, cardMsgId: msg.message_id }),
          900
        );
      }
      tgApi_(botToken, 'answerCallbackQuery', {
        callback_query_id: cq.id,
        text: 'Ketik nominalnya langsung (contoh: 450k)',
      });
      return jsonResponse_({ ok: true, action: 'paid_prompt', lead_id: leadId });
    }

    if (action === 'confirm_paid') {
      const cacheKey = 'confirm_paid_' + leadId;
      const cachedRaw = CacheService.getScriptCache().get(cacheKey);
      if (!cachedRaw) {
        tgApi_(botToken, 'answerCallbackQuery', {
          callback_query_id: cq.id,
          text: 'Konfirmasi sudah kadaluarsa. Gunakan /paid @username 450k.',
        });
        return jsonResponse_({ ok: true, action: 'confirm_paid_expired' });
      }
      CacheService.getScriptCache().remove(cacheKey);
      const pending = JSON.parse(cachedRaw);
      const confirmRowIdx = findLeadRowIndex_(leads, pending.leadId);
      if (confirmRowIdx === -1) {
        tgApi_(botToken, 'answerCallbackQuery', {
          callback_query_id: cq.id,
          text: 'Lead tidak ditemukan di tab Leads.',
        });
        return jsonResponse_({ ok: true, action: 'confirm_paid_not_found' });
      }
      const matchedLeadId = recordPaidFromReceipt_(
        leads,
        confirmRowIdx,
        pending.amount,
        pending.methodLabel,
        pending.txTime,
        actor,
        true,
        botToken,
        chatId,
        pending.cardMsgId
      );
      tgApi_(botToken, 'answerCallbackQuery', {
        callback_query_id: cq.id,
        text: `Paid ${formatRupiah_(pending.amount)} tercatat!`,
      });
      tgApi_(botToken, 'editMessageReplyMarkup', {
        chat_id: chatId,
        message_id: msg.message_id,
        reply_markup: {
          inline_keyboard: [
            [{ text: `Confirmed Paid · ${formatRupiah_(pending.amount)} · ${actor}`, callback_data: `noop:${matchedLeadId}` }],
          ],
        },
      });
      return jsonResponse_({ ok: true, action: 'confirm_paid', lead_id: matchedLeadId, amount: pending.amount });
    }

    if (action === 'cancel_paid') {
      CacheService.getScriptCache().remove('confirm_paid_' + leadId);
      tgApi_(botToken, 'answerCallbackQuery', {
        callback_query_id: cq.id,
        text: 'Dibatalkan — Sheet tidak diubah.',
      });
      tgApi_(botToken, 'editMessageReplyMarkup', {
        chat_id: chatId,
        message_id: msg.message_id,
        reply_markup: {
          inline_keyboard: [
            [{ text: `Dibatalkan · ${actor}`, callback_data: `noop:cancelled` }],
          ],
        },
      });
      return jsonResponse_({ ok: true, action: 'cancel_paid' });
    }

    const rowIdx = findLeadRowIndex_(leads, leadId);
    if (action === 'claim') {
      if (rowIdx !== -1) {
        leads.getRange(rowIdx, 11).setValue('Contacted');
        if (!leads.getRange(rowIdx, 12).getValue()) {
          leads.getRange(rowIdx, 12).setValue(nowWibFull_());
        }
        const curNotes = leads.getRange(rowIdx, 15).getValue();
        leads.getRange(rowIdx, 15).setValue(appendNote_(curNotes, `Claimed by ${actor} (${clock} WIB)`));
      }
      tgApi_(botToken, 'answerCallbackQuery', {
        callback_query_id: cq.id,
        text: rowIdx !== -1 ? `Claimed by ${actor}` : `Claimed by ${actor} (test/not in sheet)`,
      });
      tgApi_(botToken, 'editMessageReplyMarkup', {
        chat_id: chatId,
        message_id: msg.message_id,
        reply_markup: {
          inline_keyboard: [
            [{ text: `Claimed by ${actor} · ${clock} WIB`, callback_data: `noop:${leadId}` }],
            [
              { text: 'Paid', callback_data: `paid:${leadId}` },
              { text: 'Lost', callback_data: `lost:${leadId}` },
              { text: '❌', callback_data: `spam:${leadId}` },
            ],
          ],
        },
      });
      return jsonResponse_({ ok: true, action: 'claim', lead_id: leadId });
    }

    if (action === 'spam' || action === 'lost') {
      const newStatus = action === 'spam' ? 'False Positive' : 'Lost';
      const badge = action === 'spam' ? `❌ False Positive · ${actor}` : `Lost · ${actor}`;
      if (rowIdx !== -1) {
        leads.getRange(rowIdx, 11).setValue(newStatus);
        const curNotes = leads.getRange(rowIdx, 15).getValue();
        leads.getRange(rowIdx, 15).setValue(appendNote_(curNotes, `${newStatus} by ${actor} (${clock} WIB)`));
      }
      tgApi_(botToken, 'answerCallbackQuery', {
        callback_query_id: cq.id,
        text: `Marked ${newStatus}`,
      });
      tgApi_(botToken, 'editMessageReplyMarkup', {
        chat_id: chatId,
        message_id: msg.message_id,
        reply_markup: {
          inline_keyboard: [[{ text: badge, callback_data: `noop:${leadId}` }]],
        },
      });
      return jsonResponse_({ ok: true, action: action, lead_id: leadId });
    }

    tgApi_(botToken, 'answerCallbackQuery', { callback_query_id: cq.id });
    return jsonResponse_({ ok: true });
  }

  // 2. Paid amount via ForceReply (plain "450k") OR slash command ("/paid @user 450k" / reply "/paid 450k")
  if (update.message && update.message.text) {
    const msg = update.message;
    const chatId = String((msg.chat && msg.chat.id) || '');
    if (allowedChatId && chatId !== allowedChatId) {
      return jsonResponse_({ ok: true, ignored: 'chat_mismatch' });
    }

    const text = String(msg.text || '').trim();
    const actor = actorLabel_(msg.from);
    let target = '';
    let amountRaw = '';
    let cardMsgId = null;
    let promptMsgIdToDelete = null;

    // 2A. Check if replying to a ForceReply "Nominal closing..." prompt
    if (msg.reply_to_message && msg.reply_to_message.message_id) {
      const replyId = msg.reply_to_message.message_id;
      const cachedRaw = CacheService.getScriptCache().get('paid_prompt_' + replyId);
      const replyText = String(msg.reply_to_message.text || '');
      if (cachedRaw || replyText.indexOf('Nominal closing untuk') !== -1) {
        if (cachedRaw) {
          try {
            const cached = JSON.parse(cachedRaw);
            target = String(cached.leadId || '');
            cardMsgId = cached.cardMsgId || null;
          } catch (err) {
            target = extractTargetFromReply_(msg.reply_to_message);
          }
          CacheService.getScriptCache().remove('paid_prompt_' + replyId);
        } else {
          target = extractTargetFromReply_(msg.reply_to_message);
        }
        promptMsgIdToDelete = replyId;
        // Accept plain "450k" or even "/paid 450k"
        amountRaw = text.replace(/^\/paid(?:@[A-Za-z0-9_]+)?\s*/i, '').trim();
      }
    }

    // 2B. Otherwise check standard /paid slash command
    if (!target) {
      const cmdMatch = text.match(/^\/paid(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$/i);
      if (!cmdMatch) {
        return jsonResponse_({ ok: true, ignored: 'not_paid_cmd' });
      }
      const argStr = String(cmdMatch[1] || '').trim();
      const tokens = argStr ? argStr.split(/\s+/) : [];

      if (tokens.length === 1 && msg.reply_to_message) {
        target = extractTargetFromReply_(msg.reply_to_message);
        amountRaw = tokens[0];
        cardMsgId = msg.reply_to_message.message_id || null;
      } else if (tokens.length >= 2) {
        target = tokens[0];
        amountRaw = tokens.slice(1).join('');
      } else {
        tgApi_(botToken, 'sendMessage', {
          chat_id: chatId,
          reply_to_message_id: msg.message_id,
          parse_mode: 'HTML',
          text:
            'Format: <code>/paid @username 450k</code> (tanpa scroll)\n' +
            'Atau tap tombol <b>Paid</b> lalu ketik nominalnya langsung (contoh: <code>450k</code>).',
        });
        return jsonResponse_({ ok: true });
      }
    }

    const amount = parseRupiah_(amountRaw);
    if (!amount) {
      tgApi_(botToken, 'sendMessage', {
        chat_id: chatId,
        reply_to_message_id: msg.message_id,
        parse_mode: 'HTML',
        text: `⚠️ Nominal <code>${amountRaw}</code> tidak terbaca. Contoh: <code>450k</code>, <code>450rb</code>, <code>1.5jt</code>, atau <code>450000</code>.`,
      });
      return jsonResponse_({ ok: true });
    }

    const rowIdx = findLeadRowIndex_(leads, target);
    if (rowIdx === -1) {
      tgApi_(botToken, 'sendMessage', {
        chat_id: chatId,
        reply_to_message_id: msg.message_id,
        parse_mode: 'HTML',
        text: `⚠️ Lead <code>${target}</code> belum ketemu di tab Leads. Cek username-nya atau gunakan Lead ID (misal <code>/paid th_12345 450k</code>).`,
      });
      return jsonResponse_({ ok: true });
    }

    const matchedLeadId = String(leads.getRange(rowIdx, 1).getValue() || '');
    leads.getRange(rowIdx, 11).setValue('Paid');
    if (!leads.getRange(rowIdx, 12).getValue()) {
      leads.getRange(rowIdx, 12).setValue(nowWibFull_());
    }
    leads.getRange(rowIdx, 14).setValue(amount);
    const curNotes = leads.getRange(rowIdx, 15).getValue();
    leads.getRange(rowIdx, 15).setValue(
      appendNote_(curNotes, `Paid ${formatRupiah_(amount)} by ${actor} (${nowWibClock_()} WIB)`)
    );

    // Update original lead card button to show Paid amount cleanly
    if (cardMsgId) {
      tgApi_(botToken, 'editMessageReplyMarkup', {
        chat_id: chatId,
        message_id: cardMsgId,
        reply_markup: {
          inline_keyboard: [
            [{ text: `Paid · ${formatRupiah_(amount)} · ${actor}`, callback_data: `noop:${matchedLeadId}` }],
          ],
        },
      });
    }

    // Auto-delete the temporary ForceReply prompt message to keep the group tidy
    if (promptMsgIdToDelete) {
      tgApi_(botToken, 'deleteMessage', {
        chat_id: chatId,
        message_id: promptMsgIdToDelete,
      });
    }

    tgApi_(botToken, 'sendMessage', {
      chat_id: chatId,
      reply_to_message_id: msg.message_id,
      parse_mode: 'HTML',
      text:
        `<b>Recorded Paid!</b>\n` +
        `Lead: <code>${matchedLeadId}</code>\n` +
        `Nominal: <b>${formatRupiah_(amount)}</b>\n` +
        `By: ${actor}`,
    });
    return jsonResponse_({ ok: true, status: 'paid_recorded', lead_id: matchedLeadId, amount: amount });
  }

  // 3. Bukti transfer photo -> Gemini Vision OCR -> Auto-log Paid
  if (
    update.message &&
    (update.message.photo ||
      (update.message.document && String(update.message.document.mime_type || '').indexOf('image/') === 0))
  ) {
    return handleReceiptPhoto_(update.message, leads, props, botToken, allowedChatId);
  }

  return jsonResponse_({ ok: true });
}

function extractTargetFromCaption_(caption) {
  const clean = String(caption || '').trim();
  if (!clean) return '';
  const paidMatch = clean.match(/^\/paid(?:@[A-Za-z0-9_]+)?\s+(\S+)/i);
  if (paidMatch) return paidMatch[1];
  const idMatch = clean.match(/\b(th_[A-Za-z0-9_.-]+)\b/);
  if (idMatch) return idMatch[1];
  const userMatch = clean.match(/@([A-Za-z0-9_.]+)/);
  if (userMatch) return userMatch[1];
  return '';
}

function escapeHtml_(raw) {
  return String(raw || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

function extractReceiptWithGemini_(geminiKey, model, base64Image, mimeType) {
  const url =
    `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent?key=${encodeURIComponent(geminiKey)}`;
  const prompt =
    'You inspect and extract Indonesian bank transfer / QRIS / e-wallet payment receipts (BCA, Mandiri, BRI, BNI, Seabank, Jago, GoPay, OVO, Dana, ShopeePay, QRIS).\n' +
    'Also perform a strict visual authenticity inspection for obvious tampering or fake edits (font/size/sharpness mismatch on the amount/date/recipient, misaligned digits or labels, painted-over boxes/artifacts around numbers, spelling typos in official bank UI text, inconsistent currency formatting, or Pending/Failed status).\n' +
    'Return strictly JSON matching the schema:\n' +
    '- is_receipt: true ONLY if this image is a payment/transfer proof receipt.\n' +
    '- amount_rp: integer Rupiah amount of the main transfer/payment (ignore separate bank admin fees like 2500/6500; 0 if unreadable).\n' +
    '- bank_or_method: short label like "BCA", "Mandiri", "QRIS", "GoPay", etc. (empty if unknown).\n' +
    '- sender_name: short sender name if visible (empty if hidden).\n' +
    '- tx_time: short date/time string from receipt if visible (empty if unavailable).\n' +
    '- tx_status: one of "SUCCESS", "PENDING", "FAILED", "UNKNOWN".\n' +
    '- visual_suspicion: true ONLY if you see concrete signs of editing/tampering or abnormal bank UI (do NOT flag normal JPEG compression or cropped screenshots as suspicious).\n' +
    '- suspicion_reason: short Indonesian phrase explaining the visual red flag (empty string if visual_suspicion is false).';

  const payload = {
    contents: [
      {
        parts: [
          { text: prompt },
          { inline_data: { mime_type: mimeType || 'image/jpeg', data: base64Image } },
        ],
      },
    ],
    generationConfig: {
      temperature: 0.0,
      responseMimeType: 'application/json',
      responseSchema: {
        type: 'OBJECT',
        properties: {
          is_receipt: { type: 'BOOLEAN' },
          amount_rp: { type: 'NUMBER' },
          bank_or_method: { type: 'STRING' },
          sender_name: { type: 'STRING' },
          tx_time: { type: 'STRING' },
          tx_status: { type: 'STRING', enum: ['SUCCESS', 'PENDING', 'FAILED', 'UNKNOWN'] },
          visual_suspicion: { type: 'BOOLEAN' },
          suspicion_reason: { type: 'STRING' },
        },
        required: [
          'is_receipt',
          'amount_rp',
          'bank_or_method',
          'sender_name',
          'tx_time',
          'tx_status',
          'visual_suspicion',
          'suspicion_reason',
        ],
      },
    },
  };

  const resp = UrlFetchApp.fetch(url, {
    method: 'post',
    contentType: 'application/json',
    payload: JSON.stringify(payload),
    muteHttpExceptions: true,
  });
  if (resp.getResponseCode() < 200 || resp.getResponseCode() >= 300) {
    throw new Error('Gemini Vision HTTP ' + resp.getResponseCode());
  }
  const parsed = JSON.parse(resp.getContentText() || '{}');
  const candidate = parsed.candidates && parsed.candidates[0];
  const part = candidate && candidate.content && candidate.content.parts && candidate.content.parts[0];
  if (!part || typeof part.text !== 'string') {
    throw new Error('Gemini Vision returned empty response');
  }
  const raw = part.text.trim();
  const clean = raw.replace(/^```(?:json)?\s*|\s*```$/gi, '');
  return JSON.parse(clean);
}

function evaluateReceiptSuspicion_(receipt) {
  const reasons = [];
  const status = String((receipt && receipt.tx_status) || 'UNKNOWN').trim().toUpperCase();
  if (status === 'PENDING') {
    reasons.push('Status transaksi masih PENDING / Diproses');
  } else if (status === 'FAILED') {
    reasons.push('Status transaksi GAGAL / FAILED');
  }
  if (receipt && receipt.visual_suspicion === true) {
    const detail = String(receipt.suspicion_reason || '').trim();
    reasons.push(detail || 'Terdeteksi keanehan visual (font/alignment/editan)');
  }
  return {
    suspicious: reasons.length > 0,
    reason: reasons.join('; '),
  };
}

function recordPaidFromReceipt_(leads, rowIdx, amount, methodLabel, txTime, actor, manualConfirmed, botToken, chatId, cardMsgId) {
  const matchedLeadId = String(leads.getRange(rowIdx, 1).getValue() || '');
  const noteBits = [`Paid ${formatRupiah_(amount)} via ${methodLabel}`];
  if (txTime) noteBits.push(String(txTime).trim());
  if (manualConfirmed) noteBits.push('mutasi confirmed');
  noteBits.push(`by ${actor} (${nowWibClock_()} WIB)`);

  leads.getRange(rowIdx, 11).setValue('Paid');
  if (!leads.getRange(rowIdx, 12).getValue()) {
    leads.getRange(rowIdx, 12).setValue(nowWibFull_());
  }
  leads.getRange(rowIdx, 14).setValue(amount);
  const curNotes = leads.getRange(rowIdx, 15).getValue();
  leads.getRange(rowIdx, 15).setValue(appendNote_(curNotes, noteBits.join(' · ')));

  if (cardMsgId) {
    tgApi_(botToken, 'editMessageReplyMarkup', {
      chat_id: chatId,
      message_id: cardMsgId,
      reply_markup: {
        inline_keyboard: [
          [{ text: `Paid · ${formatRupiah_(amount)} · ${actor}`, callback_data: `noop:${matchedLeadId}` }],
        ],
      },
    });
  }
  return matchedLeadId;
}

function handleReceiptPhoto_(msg, leads, props, botToken, allowedChatId) {
  const chatId = String((msg.chat && msg.chat.id) || '');
  if (allowedChatId && chatId !== allowedChatId) {
    return jsonResponse_({ ok: true, ignored: 'chat_mismatch' });
  }

  let target = '';
  let cardMsgId = null;
  let promptMsgIdToDelete = null;

  if (msg.reply_to_message && msg.reply_to_message.message_id) {
    const replyId = msg.reply_to_message.message_id;
    const cachedRaw = CacheService.getScriptCache().get('paid_prompt_' + replyId);
    const replyText = String(msg.reply_to_message.text || '');
    if (cachedRaw || replyText.indexOf('Nominal closing untuk') !== -1) {
      if (cachedRaw) {
        try {
          const cached = JSON.parse(cachedRaw);
          target = String(cached.leadId || '');
          cardMsgId = cached.cardMsgId || null;
        } catch (err) {
          target = extractTargetFromReply_(msg.reply_to_message);
        }
        CacheService.getScriptCache().remove('paid_prompt_' + replyId);
      } else {
        target = extractTargetFromReply_(msg.reply_to_message);
      }
      promptMsgIdToDelete = replyId;
    } else {
      target = extractTargetFromReply_(msg.reply_to_message);
      cardMsgId = replyId;
    }
  }
  if (!target && msg.caption) {
    target = extractTargetFromCaption_(msg.caption);
  }
  if (!target) {
    // Ignore ordinary photos in the group that are not linked to a lead
    return jsonResponse_({ ok: true, ignored: 'photo_without_lead_target' });
  }

  const geminiKey = (props.getProperty('GEMINI_API_KEY') || '').trim();
  if (!geminiKey) {
    tgApi_(botToken, 'sendMessage', {
      chat_id: chatId,
      reply_to_message_id: msg.message_id,
      parse_mode: 'HTML',
      text: '⚠️ Set <code>GEMINI_API_KEY</code> di Apps Script → Script Properties dulu untuk baca bukti transfer otomatis.',
    });
    return jsonResponse_({ ok: false, error: 'GEMINI_API_KEY not set' });
  }

  const rowIdx = findLeadRowIndex_(leads, target);
  if (rowIdx === -1) {
    tgApi_(botToken, 'sendMessage', {
      chat_id: chatId,
      reply_to_message_id: msg.message_id,
      parse_mode: 'HTML',
      text: `⚠️ Lead <code>${escapeHtml_(target)}</code> belum ketemu di tab Leads.`,
    });
    return jsonResponse_({ ok: true });
  }

  let fileId = '';
  let mimeType = 'image/jpeg';
  if (msg.photo && msg.photo.length > 0) {
    // Pick highest-resolution photo thumbnail
    fileId = msg.photo[msg.photo.length - 1].file_id;
  } else if (msg.document && msg.document.file_id) {
    fileId = msg.document.file_id;
    mimeType = msg.document.mime_type || 'image/jpeg';
  }

  const fileInfo = tgApi_(botToken, 'getFile', { file_id: fileId });
  if (!fileInfo || !fileInfo.ok || !fileInfo.result || !fileInfo.result.file_path) {
    tgApi_(botToken, 'sendMessage', {
      chat_id: chatId,
      reply_to_message_id: msg.message_id,
      text: '⚠️ Gagal mengambil file gambar dari Telegram. Coba ketik /paid 450k.',
    });
    return jsonResponse_({ ok: false, error: 'getFile failed' });
  }

  const fileResp = UrlFetchApp.fetch(
    `https://api.telegram.org/file/bot${botToken}/${fileInfo.result.file_path}`,
    { muteHttpExceptions: true }
  );
  const b64 = Utilities.base64Encode(fileResp.getContent());
  const model = (props.getProperty('GEMINI_MODEL') || '').trim() || DEFAULT_GEMINI_MODEL;

  let receipt;
  try {
    receipt = extractReceiptWithGemini_(geminiKey, model, b64, mimeType);
  } catch (err) {
    tgApi_(botToken, 'sendMessage', {
      chat_id: chatId,
      reply_to_message_id: msg.message_id,
      text: '⚠️ Gagal membaca bukti transfer. Coba ketik /paid 450k atau tap Paid.',
    });
    return jsonResponse_({ ok: false, error: String(err) });
  }

  const amount = Math.round(Number(receipt && receipt.amount_rp ? receipt.amount_rp : 0));
  if (!receipt || !receipt.is_receipt || amount <= 0) {
    tgApi_(botToken, 'sendMessage', {
      chat_id: chatId,
      reply_to_message_id: msg.message_id,
      text: '⚠️ Nominal transfer tidak terbaca jelas dari gambar ini. Silakan tap Paid atau ketik /paid @username 450k.',
    });
    return jsonResponse_({ ok: true, status: 'unreadable_receipt' });
  }

  const actor = actorLabel_(msg.from);
  const matchedLeadId = String(leads.getRange(rowIdx, 1).getValue() || '');
  const methodLabel = String(receipt.bank_or_method || 'Transfer').trim();
  const txTime = String(receipt.tx_time || '').trim();

  if (promptMsgIdToDelete) {
    tgApi_(botToken, 'deleteMessage', {
      chat_id: chatId,
      message_id: promptMsgIdToDelete,
    });
  }

  // Visual suspicion gate: hold Sheet update until admin confirms bank mutation
  const check = evaluateReceiptSuspicion_(receipt);
  if (check.suspicious) {
    const token = String(msg.message_id) + '_' + String(Date.now()).slice(-5);
    CacheService.getScriptCache().put(
      'confirm_paid_' + token,
      JSON.stringify({
        leadId: matchedLeadId,
        amount: amount,
        methodLabel: methodLabel,
        txTime: txTime,
        cardMsgId: cardMsgId,
      }),
      900
    );
    tgApi_(botToken, 'sendMessage', {
      chat_id: chatId,
      reply_to_message_id: msg.message_id,
      parse_mode: 'HTML',
      text:
        `⚠️ <b>Indikasi Struk Mencurigakan — Belum Dicatat Paid!</b>\n` +
        `Lead: <code>${escapeHtml_(matchedLeadId)}</code>\n` +
        `Terbaca: <b>${formatRupiah_(amount)}</b> (${escapeHtml_(methodLabel)})\n` +
        `Catatan: <i>${escapeHtml_(check.reason)}</i>\n\n` +
        `Cek mutasi rekening dulu sebelum konfirmasi.`,
      reply_markup: {
        inline_keyboard: [
          [{ text: 'Confirm Paid (Sudah Cek Mutasi)', callback_data: `confirm_paid:${token}` }],
          [{ text: 'Batal', callback_data: `cancel_paid:${token}` }],
        ],
      },
    });
    return jsonResponse_({ ok: true, status: 'pending_manual_confirm', lead_id: matchedLeadId, amount: amount });
  }

  recordPaidFromReceipt_(
    leads,
    rowIdx,
    amount,
    methodLabel,
    txTime,
    actor,
    false,
    botToken,
    chatId,
    cardMsgId
  );

  tgApi_(botToken, 'sendMessage', {
    chat_id: chatId,
    reply_to_message_id: msg.message_id,
    parse_mode: 'HTML',
    text:
      `<b>Recorded Paid (Bukti Transfer)!</b>\n` +
      `Lead: <code>${escapeHtml_(matchedLeadId)}</code>\n` +
      `Nominal: <b>${formatRupiah_(amount)}</b> (${escapeHtml_(methodLabel)})\n` +
      `By: ${escapeHtml_(actor)}`,
  });
  return jsonResponse_({ ok: true, status: 'paid_from_receipt', lead_id: matchedLeadId, amount: amount });
}

/**
 * Authenticated POST endpoint for:
 *   1. Telegram Bot webhook (when ?tg_secret=... query param is present)
 *   2. GitHub Actions watcher, healthcheck, & false-positive export (when JSON body contains secret)
 */
function doPost(e) {
  const lock = LockService.getScriptLock();
  try {
    lock.waitLock(10000);
    const props = PropertiesService.getScriptProperties();
    const expectedSecret = (props.getProperty('WEBHOOK_SECRET') || '').trim();
    if (!expectedSecret) {
      return jsonResponse_({ ok: false, error: 'WEBHOOK_SECRET not configured in Script Properties' });
    }

    const raw = (e && e.postData && e.postData.contents) ? e.postData.contents : '{}';
    const payload = JSON.parse(raw);

    // Branch A: Telegram Bot Webhook (?tg_secret=...)
    // IMPORTANT: Return nothing (bare `return;`) so Apps Script responds HTTP 200 to Telegram
    // instead of a ContentService HTTP 302 redirect (which Telegram does not follow).
    const tgSecret = (e && e.parameter && e.parameter.tg_secret) ? String(e.parameter.tg_secret).trim() : '';
    if (tgSecret) {
      if (tgSecret === expectedSecret) {
        handleTelegramUpdate_(payload, props);
      }
      return;
    }

    // Branch B: GitHub Actions Watcher / Healthcheck / Eval Sync POST
    if (!payload.secret || payload.secret !== expectedSecret) {
      return jsonResponse_({ ok: false, error: 'Unauthorized' });
    }

    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const eventType = String(payload.type || 'lead').toLowerCase();

    if (eventType === 'export_false_positives') {
      const leads = ss.getSheetByName(LEADS_SHEET);
      if (!leads || leads.getLastRow() < 2) {
        return jsonResponse_({ ok: true, count: 0, rows: [] });
      }
      const values = leads.getRange(2, 1, leads.getLastRow() - 1, 11).getValues();
      const fpRows = [];
      for (let i = 0; i < values.length; i++) {
        if (String(values[i][10] || '').trim() === 'False Positive') {
          fpRows.push({
            lead_id: String(values[i][0] || '').trim(),
            post_snippet: String(values[i][3] || '').trim(),
            keyword_source: String(values[i][4] || '').trim(),
            category: String(values[i][5] || '').trim(),
            area_detected: String(values[i][6] || '').trim(),
            urgency_tier: String(values[i][7] || '').trim(),
            reason: String(values[i][9] || '').trim(),
          });
        }
      }
      return jsonResponse_({ ok: true, count: fpRows.length, rows: fpRows });
    }

    if (eventType === 'health') {
      let health = ss.getSheetByName(HEALTH_SHEET);
      if (!health) {
        setupSheet();
        health = ss.getSheetByName(HEALTH_SHEET);
      }
      health.appendRow([
        payload.checked_at_wib || '',
        payload.source || 'healthcheck',
        payload.status || 'ok',
        payload.details || '',
      ]);
      return jsonResponse_({ ok: true, status: 'logged' });
    }

    const leadId = String(payload.lead_id || '').trim();
    if (!leadId) {
      return jsonResponse_({ ok: false, error: 'Missing lead_id' });
    }

    let leads = ss.getSheetByName(LEADS_SHEET);
    if (!leads) {
      setupSheet();
      leads = ss.getSheetByName(LEADS_SHEET);
    }

    const lastRow = leads.getLastRow();
    if (lastRow >= 2) {
      const existingIds = leads.getRange(2, 1, lastRow - 1, 1).getValues();
      for (let i = 0; i < existingIds.length; i++) {
        if (String(existingIds[i][0]).trim() === leadId) {
          return jsonResponse_({ ok: true, status: 'duplicate', lead_id: leadId });
        }
      }
    }

    const nextRow = lastRow + 1;
    const latencyFormula = `=IF(OR(B${nextRow}="",L${nextRow}=""),"",IFERROR(ROUND((L${nextRow}-B${nextRow})*1440,1),""))`;
    const rowValues = [
      leadId,
      payload.detected_at_wib || '',
      payload.post_url || '',
      payload.post_snippet || '',
      payload.keyword_source || '',
      payload.category || '',
      payload.area_detected || '',
      payload.urgency_tier || 'NORMAL',
      payload.confidence === undefined || payload.confidence === null ? '' : payload.confidence,
      payload.reason || '',
      payload.status || 'New',
      '',              // first_reply_at
      latencyFormula,  // reply_latency_mins
      '',              // order_value_rp
      '',              // notes
    ];
    leads.getRange(nextRow, 1, 1, rowValues.length).setValues([rowValues]);

    return jsonResponse_({ ok: true, status: 'inserted', lead_id: leadId });
  } catch (err) {
    return jsonResponse_({ ok: false, error: String(err && err.message ? err.message : err) });
  } finally {
    lock.releaseLock();
  }
}
