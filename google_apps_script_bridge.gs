/**
 * ============================================================================
 * 일쩜오도(1.5°) 재고현황 | Google Drive 영구 저장 브리지 (Google Apps Script)
 * ============================================================================
 * [설치 방법 - 약 3분 소요]
 * 1. 회사 Google Drive (drive.google.com) 접속 → [+ 새로 만들기] → [더보기] → [Google Apps Script]
 * 2. 편집기 기존 코드를 모두 지우고 아래 전체 코드를 그대로 붙여넣습니다.
 * 3. 아래 API_TOKEN 값을 본인만의 비밀 문자열(예: "iljeomodo-secret-2026")로 바꿉니다.
 * 4. 상단 [저장(Ctrl+S)] 클릭 → 우측 상단 [배포] → [새 배포] 클릭
 *    - 유형 선택: [웹 앱]
 *    - 다음 사용자 권한으로 실행: [나(대표님 계정)]
 *    - 액세스 권한이 있는 사용자: [모든 사용자]  <-- Render 서버가 통신할 수 있도록 반드시 선택!
 * 5. [배포] 클릭 후 권한 승인 진행 → 생성된 [웹 앱 URL] (https://script.google.com/macros/s/.../exec) 복사
 * 6. Render 대시보드 → [Environment] 탭에 아래 환경변수 추가 후 저장:
 *    - GOOGLE_APPS_SCRIPT_URL = 복사한 웹 앱 URL
 *    - GOOGLE_APPS_SCRIPT_TOKEN = 위에서 설정한 API_TOKEN 값
 *    - ADMIN_PIN = 원하는 관리자 PIN 번호 (예: 1500)
 * ============================================================================
 */

const DB_FOLDER_NAME = "일쩜오도_재고현황_DB";
const DB_FILE_NAME = "iljeomodo_inventory_db.json";
const SETTLEMENT_DUE_FILE_NAME = "iljeomodo_settlement_due_dates.json";
const SETTLEMENT_BUNDLE_FILE_NAME = "iljeomodo_settlement_bundle_confirmations.json";
const FOOD_CLASSIFICATION_FILE_NAME = "iljeomodo_food_classification.json";
const PNL_CLOSE_PREFIX = "iljeomodo_pnl_close_";
const PNL_CLOSE_MAX_REQUEST = 4 * 1024 * 1024;
const PNL_CLOSE_MAX_XLSX = 2 * 1024 * 1024;

// ⚠️ Render 환경변수 GOOGLE_APPS_SCRIPT_TOKEN 과 반드시 동일하게 맞춰주세요!
const API_TOKEN = "iljeomodo-drive-secret-token";

function doGet(e) {
  return jsonResponse({
    success: true,
    service: "iljeomodo-drive-bridge",
    message: "일쩜오도 Google Drive 영구 저장 브리지가 정상 가동 중입니다."
  });
}

function doPost(e) {
  var lock = LockService.getScriptLock();
  var startedAt = Date.now();
  try {
    lock.waitLock(15000);

    var rawBody = (e && e.postData && e.postData.contents) ? e.postData.contents : "{}";
    var body = JSON.parse(rawBody);

    var configuredToken = PropertiesService.getScriptProperties().getProperty('API_TOKEN') || API_TOKEN;
    if (!body.token || body.token !== configuredToken) {
      return jsonResponse({ success: false, error: "Unauthorized: Invalid token" });
    }

    var action = body.action || "ping";
    if (action.indexOf('backup_') === 0) {
      return jsonResponse(handleFileBackup(action, body.payload || {}));
    }
    if (action === "settlement_due_load" || action === "settlement_due_save") {
      return jsonResponse(handleSettlementDue(action, body.payload || {}));
    }
    if (action === "settlement_bundle_load" || action === "settlement_bundle_save") {
      return jsonResponse(handleSettlementBundle(action, body.payload || {}));
    }
    if (action === "settlement_match_load" || action === "settlement_match_save") {
      return jsonResponse(handleSettlementMatch(action, body.payload || {}));
    }
    if (action === "manual_sales_load" || action === "manual_sales_save") {
      return jsonResponse(handleManualSales(action, body.payload || {}));
    }
    if (action === "food_classification_load" || action === "food_classification_save") {
      return jsonResponse(handleFoodClassification(action, body.payload || {}));
    }
    if (action === 'pnl_close_load' || action === 'pnl_close_append' ||
        action === 'pnl_close_overview' || action === 'pnl_close_get') {
      if (rawBody.length > PNL_CLOSE_MAX_REQUEST) return jsonResponse({success:false,error:'archive_request_too_large'});
      return jsonResponse(handlePnlClose(action, body.payload || {}, startedAt));
    }
    if (action === "ping") {
      return jsonResponse({
        success: true,
        message: "pong",
        folderName: DB_FOLDER_NAME,
        fileName: DB_FILE_NAME
      });
    }

    var file = findDbFile();

    if (action === "load") {
      if (!file) {
        return jsonResponse({
          success: true,
          exists: false,
          data: null
        });
      }
      var content = file.getBlob().getDataAsString("UTF-8");
      var parsed = content ? JSON.parse(content) : {};
      return jsonResponse({
        success: true,
        exists: true,
        fileId: file.getId(),
        updatedAt: file.getLastUpdated().toISOString(),
        data: parsed
      });
    }

    if (action === "save") {
      if (
        !body.payload ||
        typeof body.payload !== "object" ||
        Array.isArray(body.payload) ||
        !Array.isArray(body.payload.master_products) ||
        (body.payload.master_products.length === 0 && !body.force)
      ) {
        return jsonResponse({ success: false, error: "Invalid or empty payload object (master_products missing)" });
      }
      var jsonStr = JSON.stringify(body.payload, null, 2);
      var targetFolder = null;
      if (!file) {
        targetFolder = findOrCreateFolder();
        var blob = Utilities.newBlob(jsonStr, "application/json", DB_FILE_NAME);
        file = targetFolder.createFile(blob);
      } else {
        // 일일 1회(KST 기준) 덮어쓰기 전 안전 백업 스냅샷 생성 (최근 30일 보관)
        try {
          var prevContent = file.getBlob().getDataAsString("UTF-8");
          if (prevContent && prevContent.length > 2) {
            var kstToday = Utilities.formatDate(new Date(), "GMT+9", "yyyy-MM-dd");
            var backupName = "iljeomodo_backup_" + kstToday + ".json";
            var parents = file.getParents();
            targetFolder = parents.hasNext() ? parents.next() : findOrCreateFolder();
            if (!targetFolder.getFilesByName(backupName).hasNext()) {
              targetFolder.createFile(Utilities.newBlob(prevContent, "application/json", backupName));
              pruneOldDailyBackups(targetFolder, 30);
            }
          }
        } catch (bakErr) {}
        file.setContent(jsonStr);
      }
      return jsonResponse({
        success: true,
        fileId: file.getId(),
        fileName: file.getName(),
        updatedAt: new Date().toISOString()
      });
    }

    return jsonResponse({ success: false, error: "Unknown action: " + action });
  } catch (err) {
    return jsonResponse({ success: false, error: String(err) });
  } finally {
    try {
      lock.releaseLock();
    } catch (ignore) {}
  }
}

function handleSettlementDue(action, payload) {
  var folder = findOrCreateFolder();
  var files = folder.getFilesByName(SETTLEMENT_DUE_FILE_NAME);
  var file = files.hasNext() ? files.next() : null;
  var dates = file ? JSON.parse(file.getBlob().getDataAsString('UTF-8')) : {};
  if (!dates || typeof dates !== 'object' || Array.isArray(dates)) throw new Error('Invalid settlement due document');
  if (action === 'settlement_due_load') return { success: true, dates: dates };
  var id = String(payload.invoice_id || '').trim();
  var due = String(payload.due_date || '').trim();
  if (!/^[0-9A-Za-z-]{8,64}$/.test(id) || (due && !/^\d{4}-\d{2}-\d{2}$/.test(due))) {
    return { success: false, error: 'Invalid invoice ID or due date' };
  }
  if (due) dates[id] = due; else delete dates[id];
  var content = JSON.stringify(dates);
  if (file) file.setContent(content);
  else folder.createFile(Utilities.newBlob(content, 'application/json', SETTLEMENT_DUE_FILE_NAME));
  return { success: true, dates: dates };
}

function handleSettlementBundle(action, payload) {
  var folder = findOrCreateFolder();
  var files = folder.getFilesByName(SETTLEMENT_BUNDLE_FILE_NAME);
  var file = files.hasNext() ? files.next() : null;
  var confirmations = file ? JSON.parse(file.getBlob().getDataAsString('UTF-8')) : {};
  if (!confirmations || typeof confirmations !== 'object' || Array.isArray(confirmations)) throw new Error('Invalid settlement bundle document');
  if (action === 'settlement_bundle_load') return { success: true, confirmations: confirmations };
  var groupId = String(payload.group_id || '').trim();
  var transactionId = String(payload.transaction_id || '').trim();
  if (!/^[0-9a-f]{24}$/.test(groupId) || !/^[0-9a-f]{24}$/.test(transactionId) || typeof payload.confirmed !== 'boolean') {
    return { success: false, error: 'Invalid settlement bundle confirmation' };
  }
  if (payload.confirmed) confirmations[groupId] = transactionId;
  else delete confirmations[groupId];
  var content = JSON.stringify(confirmations);
  if (file) file.setContent(content);
  else folder.createFile(Utilities.newBlob(content, 'application/json', SETTLEMENT_BUNDLE_FILE_NAME));
  return { success: true, confirmations: confirmations };
}

function handleFoodClassification(action, payload) {
  var folder = findOrCreateFolder();
  var files = folder.getFilesByName(FOOD_CLASSIFICATION_FILE_NAME);
  var file = files.hasNext() ? files.next() : null;
  var decisions = file ? JSON.parse(file.getBlob().getDataAsString('UTF-8')) : {};
  if (!decisions || typeof decisions !== 'object' || Array.isArray(decisions)) throw new Error('Invalid food classification document');
  if (action === 'food_classification_load') return {success:true, decisions:decisions};
  var key = String(payload.key || '');
  var status = String(payload.food_status || '');
  var category = String(payload.category || '').trim();
  if (!/^(party:[^:]{1,200}|bank:[0-9a-f]{24})$/.test(key) ||
      (status && status !== '식품부문 포함' && status !== '식품부문 제외') ||
      (status === '식품부문 포함' && !category) || category.length > 120) {
    return {success:false, error:'Invalid food classification'};
  }
  if (status) decisions[key] = {food_status:status, category:status === '식품부문 포함' ? category : ''};
  else delete decisions[key];
  var content = JSON.stringify(decisions);
  if (file) file.setContent(content);
  else folder.createFile(Utilities.newBlob(content, 'application/json', FOOD_CLASSIFICATION_FILE_NAME));
  return {success:true, decisions:decisions};
}

function handlePnlClose(action, payload, startedAt) {
  if (action === 'pnl_close_overview') {
    var months = payload.months;
    if (!Array.isArray(months) || months.length > 48 || new Set(months).size !== months.length ||
        months.some(function(m) { return typeof m !== 'string' || !/^\d{4}-(0[1-9]|1[0-2])$/.test(m); }))
      return {success:false,error:'invalid_months'};
    var overview = {};
    months.forEach(function(m) { overview[m] = []; });
    var all = findOrCreateFolder().getFiles();
    while (all.hasNext()) {
      var candidate = all.next();
      var match = /^iljeomodo_pnl_close_(\d{4}-\d{2})_([0-9A-Za-z_.+]+)\.json$/.exec(candidate.getName());
      if (!match || !Object.prototype.hasOwnProperty.call(overview, match[1])) continue;
      var stored = JSON.parse(candidate.getBlob().getDataAsString('UTF-8'));
      overview[match[1]].push({view_json: stored.view_json,
        view_sha256: stored.view_sha256, event_sha256: stored.event_sha256});
    }
    months.forEach(function(m) { overview[m].sort(function(a,b) {
      return JSON.parse(a.view_json).id.localeCompare(JSON.parse(b.view_json).id);
    }); });
    return {success:true,records:overview};
  }
  var bodyJson = action === 'pnl_close_append' ? payload.body_json : null;
  var event = bodyJson && typeof bodyJson === 'string' ? JSON.parse(bodyJson) : null;
  var month = action === 'pnl_close_load' ? payload.month : event && event.month;
  if (action === 'pnl_close_get') month = payload.month;
  if (typeof month !== 'string' || !/^\d{4}-(0[1-9]|1[0-2])$/.test(month))
    return {success:false,error:'invalid_month'};
  var folder = findOrCreateFolder();
  if (action === 'pnl_close_get') {
    var id = String(payload.id || '');
    if (!/^[0-9A-Za-z_.+]{20,90}$/.test(id)) return {success:false,error:'invalid_id'};
    var one = folder.getFilesByName(PNL_CLOSE_PREFIX + month + '_' + id + '.json');
    if (!one.hasNext()) return {success:false,error:'archive_missing'};
    var found = one.next();
    if (one.hasNext()) return {success:false,error:'archive_conflict'};
    return {success:true,record:JSON.parse(found.getBlob().getDataAsString('UTF-8'))};
  }
  var files = folder.getFiles();
  var names = [];
  var prefix = PNL_CLOSE_PREFIX + month + '_';
  while (files.hasNext()) {
    var file = files.next();
    if (file.getName().indexOf(prefix) === 0 && /\.json$/.test(file.getName())) names.push(file);
  }
  names.sort(function(a,b) { return a.getName().localeCompare(b.getName()); });
  var records = names.map(function(file) { return JSON.parse(file.getBlob().getDataAsString('UTF-8')); });
  if (action === 'pnl_close_load') return {success:true,records:records};
  var head = records.length ? JSON.parse(records[records.length - 1].body_json).id : null;
  if (typeof payload.view_json !== 'string' ||
      !/^[0-9a-f]{64}$/.test(String(payload.view_sha256 || '')) ||
      !/^[0-9a-f]{64}$/.test(String(payload.event_sha256 || '')) ||
      genPnlHash(bodyJson) !== payload.event_sha256 ||
      genPnlHash(payload.view_json) !== payload.view_sha256 ||
      event.view_sha256 !== payload.view_sha256 ||
      pnlCloseStripFields(bodyJson, {xlsx_base64:true, view_sha256:true}) !== payload.view_json)
    return {success:false,error:'archive_hash_mismatch'};
  if (payload.expected_head !== head || !event || event.previous_id !== head ||
      !/^[0-9A-Za-z_.+]{20,90}$/.test(String(event.id || '')) ||
      (event.kind !== 'confirm' && event.kind !== 'release'))
    return {success:false,error:'archive_conflict'};
  if (event.kind === 'confirm') {
    if (typeof event.xlsx_base64 !== 'string' || event.xlsx_base64.length > Math.ceil(PNL_CLOSE_MAX_XLSX / 3) * 4 + 4)
      return {success:false,error:'archive_xlsx_too_large'};
    var bytes = Utilities.base64Decode(event.xlsx_base64);
    if (bytes.length > PNL_CLOSE_MAX_XLSX || genPnlHash(bytes) !== event.xlsx_sha256)
      return {success:false,error:'archive_xlsx_invalid'};
  } else if (typeof event.reason !== 'string' || !event.reason.trim() || event.reason.length > 500) {
    return {success:false,error:'release_invalid'};
  }
  var name = prefix + event.id + '.json';
  if (folder.getFilesByName(name).hasNext()) return {success:false,error:'archive_conflict'};
  // Persist Python's exact hash-input strings. JSON.stringify only wraps strings;
  // it never reserializes their numeric tokens (e.g. 26391150.0).
  var content = JSON.stringify({body_json:bodyJson, view_json:payload.view_json,
    view_sha256:payload.view_sha256, event_sha256:payload.event_sha256});
  if (Utilities.newBlob(content).getBytes().length > PNL_CLOSE_MAX_REQUEST)
    return {success:false,error:'archive_request_too_large'};
  if (Date.now() - startedAt > 20000)
    return {success:false,error:'archive_execution_budget_exceeded'};
  // One immutable file is the commit boundary: no record/XLSX split and no overwrite.
  folder.createFile(Utilities.newBlob(content, 'application/json', name));
  return {success:true,id:event.id};
}

function pnlCloseStripFields(raw, drop) {
  if (typeof raw !== 'string' || raw.charAt(0) !== '{' || raw.charAt(raw.length - 1) !== '}') return null;
  var parts = [], start = 1, depth = 1, quoted = false, escaped = false;
  for (var i = 1; i < raw.length - 1; i++) {
    var c = raw.charAt(i);
    if (quoted) {
      if (escaped) escaped = false;
      else if (c === '\\') escaped = true;
      else if (c === '"') quoted = false;
    } else if (c === '"') quoted = true;
    else if (c === '{' || c === '[') depth++;
    else if (c === '}' || c === ']') depth--;
    else if (c === ',' && depth === 1) { parts.push(raw.slice(start, i)); start = i + 1; }
    if (depth < 1) return null;
  }
  if (quoted || depth !== 1) return null;
  parts.push(raw.slice(start, raw.length - 1));
  var seen = {}, kept = [];
  for (var j = 0; j < parts.length; j++) {
    var match = /^\s*("(?:\\.|[^"\\])*")\s*:/.exec(parts[j]);
    if (!match) return null;
    var key = JSON.parse(match[1]);
    if (Object.prototype.hasOwnProperty.call(seen, key)) return null;
    seen[key] = true;
    if (!drop[key]) kept.push(parts[j]);
  }
  return '{' + kept.join(',') + '}';
}

function genPnlHash(bytes) {
  var digest = typeof bytes === 'string'
    ? Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, bytes, Utilities.Charset.UTF_8)
    : Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, bytes);
  return digest.map(function(b) {
    return ('0' + ((b + 256) % 256).toString(16)).slice(-2);
  }).join('');
}

function findOrCreateFolder() {
  var folders = DriveApp.getFoldersByName(DB_FOLDER_NAME);
  if (folders.hasNext()) {
    return folders.next();
  }
  return DriveApp.createFolder(DB_FOLDER_NAME);
}

function findDbFile() {
  var folders = DriveApp.getFoldersByName(DB_FOLDER_NAME);
  if (folders.hasNext()) {
    var folder = folders.next();
    var files = folder.getFilesByName(DB_FILE_NAME);
    if (files.hasNext()) {
      return files.next();
    }
  }
  // 폴더 외부 루트 등에서 동일 이름 파일 탐색 대비
  var rootFiles = DriveApp.getFilesByName(DB_FILE_NAME);
  if (rootFiles.hasNext()) {
    return rootFiles.next();
  }
  return null;
}

function pruneOldDailyBackups(folder, maxKeep) {
  var backups = [];
  var files = folder.getFiles();
  while (files.hasNext()) {
    var f = files.next();
    if (/^iljeomodo_backup_\d{4}-\d{2}-\d{2}\.json$/.test(f.getName())) {
      backups.push(f);
    }
  }
  if (backups.length <= maxKeep) {
    return;
  }
  backups.sort(function(a, b) {
    return a.getName() < b.getName() ? 1 : (a.getName() > b.getName() ? -1 : 0);
  });
  for (var i = maxKeep; i < backups.length; i++) {
    try {
      backups[i].setTrashed(true);
    } catch (ignore) {}
  }
}

function jsonResponse(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

// Immutable content-addressed file backups. Never writes the live inventory DB.
// Each successful publish keeps a permanent manifest version, then updates latest.
function backupFolder(name) {
  var root = findOrCreateFolder();
  var found = root.getFoldersByName(name);
  return found.hasNext() ? found.next() : root.createFolder(name);
}

function backupFile(folder, name) {
  var files = folder.getFilesByName(name);
  return files.hasNext() ? files.next() : null;
}

function backupHash(bytes) {
  return Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, bytes)
    .map(function(b) { return ('0' + ((b + 256) % 256).toString(16)).slice(-2); }).join('');
}

function handleFileBackup(action, payload) {
  var objects = backupFolder('pipeline_objects');
  var manifests = backupFolder('pipeline_manifests');
  var latest = backupFile(manifests, 'latest.json');
  if (action === 'backup_manifest') {
    if (payload.revision) {
      if (!/^[a-f0-9]{64}$/.test(payload.revision)) throw new Error('Invalid revision');
      latest = backupFile(manifests, payload.revision + '.json');
    }
    return {success: true, data: latest ? JSON.parse(latest.getBlob().getDataAsString('UTF-8')) : null};
  }
  if (action === 'backup_put' || action === 'backup_get') {
    if (!/^[a-f0-9]{64}$/.test(payload.sha256 || '')) throw new Error('Invalid object hash');
    var object = backupFile(objects, payload.sha256);
    if (action === 'backup_put') {
      var bytes = Utilities.base64Decode(payload.content_base64 || '');
      if (bytes.length > 32 * 1024 * 1024) throw new Error('Object exceeds 32 MiB; use local Drive sync for larger files');
      if (backupHash(bytes) !== payload.sha256) throw new Error('Object checksum mismatch');
      if (object && backupHash(object.getBlob().getBytes()) !== payload.sha256) throw new Error('Existing object checksum mismatch');
      if (!object) object = objects.createFile(Utilities.newBlob(bytes, 'application/octet-stream', payload.sha256));
      return {success: true, sha256: payload.sha256, fileId: object.getId()};
    }
    if (!object) throw new Error('Object not found');
    return {success: true, content_base64: Utilities.base64Encode(object.getBlob().getBytes())};
  }
  if (action === 'backup_publish') {
    var data = payload.manifest;
    if (!data || !data.files || !data.files['web_dashboard/dashboard_data.json'] ||
        !/^[a-f0-9]{64}$/.test(data.revision || '') || !/^\d{4}-\d{2}-\d{2}$/.test(data.report_date || '')) {
      throw new Error('Invalid manifest');
    }
    var old = latest ? JSON.parse(latest.getBlob().getDataAsString('UTF-8')) : null;
    if (old && old.revision === data.revision) return {success: true, revision: data.revision};
    if ((old ? old.revision : null) !== (payload.previous_revision || null)) throw new Error('Concurrent publish; retry');
    if (old && old.report_date > data.report_date) throw new Error('Refusing older dashboard');
    if (old && old.dashboard_generated_at && data.dashboard_generated_at &&
        Date.parse(old.dashboard_generated_at) > Date.parse(data.dashboard_generated_at)) {
      throw new Error('Refusing older dashboard generation');
    }
    Object.keys(data.files).forEach(function(path) {
      var entry = data.files[path];
      if (!/^[a-f0-9]{64}$/.test(entry.sha256 || '') || !backupFile(objects, entry.sha256)) {
        throw new Error('Missing backup object');
      }
    });
    var encoded = JSON.stringify(data);
    if (!backupFile(manifests, data.revision + '.json')) {
      manifests.createFile(Utilities.newBlob(encoded, 'application/json', data.revision + '.json'));
    }
    if (latest) latest.setContent(encoded);
    else manifests.createFile(Utilities.newBlob(encoded, 'application/json', 'latest.json'));
    return {success: true, revision: data.revision};
  }
  throw new Error('Unknown backup action');
}

