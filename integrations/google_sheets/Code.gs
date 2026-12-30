/**
 * Threads Lead Watcher — Google Sheets Mini-CRM Web App
 *
 * Setup:
 *   1. Open a Google Sheet -> Extensions -> Apps Script -> paste this file as Code.gs.
 *   2. Project Settings -> Script Properties -> add key `WEBHOOK_SECRET` with a strong random string.
 *   3. Run `setupSheet()` once from the editor (or via the "Threads CRM" menu in the Sheet).
 *   4. Deploy -> New deployment -> Web app -> Execute as: Me -> Who has access: Anyone.
 *   5. Save the Web App URL as `SHEETS_WEBHOOK_URL` and secret as `SHEETS_WEBHOOK_SECRET` in GitHub Secrets.
 */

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
    .addToUi();
}

/**
 * Safely creates/repairs Leads, Attribution, and SystemHealth tabs without wiping existing data.
 */
function setupSheet() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();

  // 1. Leads tab
  let leads = ss.getSheetByName(LEADS_SHEET);
  if (!leads) {
    leads = ss.insertSheet(LEADS_SHEET);
  }
  if (leads.getLastRow() === 0) {
    leads.getRange(1, 1, 1, LEADS_HEADERS.length).setValues([LEADS_HEADERS]);
  } else {
    // Ensure header row stays aligned without touching row 2+
    leads.getRange(1, 1, 1, LEADS_HEADERS.length).setValues([LEADS_HEADERS]);
  }
  leads.setFrozenRows(1);
  leads.getRange(1, 1, 1, LEADS_HEADERS.length)
    .setFontWeight('bold')
    .setBackground('#f3f4f6');

  // Status dropdown validation on column K (rows 2..1000)
  const statusRule = SpreadsheetApp.newDataValidation()
    .requireValueInList(STATUS_OPTIONS, true)
    .setAllowInvalid(false)
    .build();
  leads.getRange(2, 11, 999, 1).setDataValidation(statusRule);

  // Number formatting: confidence (col I), reply_latency_mins (col M), order_value_rp (col N)
  leads.getRange(2, 9, 999, 1).setNumberFormat('0.00');
  leads.getRange(2, 13, 999, 1).setNumberFormat('0.0');
  leads.getRange(2, 14, 999, 1).setNumberFormat('"Rp "#,##0');

  // 2. Attribution tab (formulas only; safe to rebuild)
  let attr = ss.getSheetByName(ATTRIBUTION_SHEET);
  if (!attr) {
    attr = ss.insertSheet(ATTRIBUTION_SHEET);
  }
  buildAttributionTab_(attr);

  // 3. SystemHealth tab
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

  // Primary KPI table: Attribution by keyword_source (Rows 1..22)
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

  // Totals row (Row 23)
  sheet.getRange('A23').setValue('TOTAL').setFontWeight('bold');
  sheet.getRange('B23').setFormula('=SUM(B3:B22)').setFontWeight('bold');
  sheet.getRange('C23').setFormula('=SUM(C3:C22)').setFontWeight('bold');
  sheet.getRange('D23').setFormula('=SUM(D3:D22)').setFontWeight('bold');
  sheet.getRange('E23').setFormula('=IFERROR(D23/B23,0)').setFontWeight('bold');
  sheet.getRange('F23').setFormula('=SUM(F3:F22)').setFontWeight('bold');
  sheet.getRange('G23').setFormula('=IFERROR(F23/D23,0)').setFontWeight('bold');
  sheet.getRange('H23').setFormula('=IFERROR(COUNTIF(Leads!$K$2:$K,"False Positive")/B23,0)').setFontWeight('bold');

  // Secondary summary 1: By Area Detected (Rows 26..40)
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

  // Secondary summary 2: By Category (Rows 43..52)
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

  // Formatting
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

/**
 * Authenticated idempotent POST endpoint for Leads and SystemHealth events.
 */
function doPost(e) {
  const lock = LockService.getScriptLock();
  try {
    lock.waitLock(10000);
    const expectedSecret = PropertiesService.getScriptProperties().getProperty('WEBHOOK_SECRET') || '';
    if (!expectedSecret) {
      return jsonResponse_({ ok: false, error: 'WEBHOOK_SECRET not configured in Script Properties' });
    }

    const raw = (e && e.postData && e.postData.contents) ? e.postData.contents : '{}';
    const payload = JSON.parse(raw);
    if (!payload.secret || payload.secret !== expectedSecret) {
      return jsonResponse_({ ok: false, error: 'Unauthorized' });
    }

    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const eventType = String(payload.type || 'lead').toLowerCase();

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

    // Default: lead row insert with deterministic lead_id deduplication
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
      '',              // first_reply_at (manual timestamp)
      latencyFormula,  // reply_latency_mins (auto formula)
      '',              // order_value_rp (manual numeric input)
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
