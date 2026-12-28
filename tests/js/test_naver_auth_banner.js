const { makeApp, idle, ok, done } = require('./harness');
(async () => {
  let expired = true;
  const { w, run } = makeApp({
    '/api/workflow/status': () => ({ queue: [], subscriptions: [], download_busy: false, naver_login_expired: expired }),
    '/api/settings/naver-login': () => ({ saved: true, source: 'settings', expired }),
  });
  await idle();
  const $ = (id) => w.document.getElementById(id);
  w.Element.prototype.scrollIntoView = () => {};
  ok(!$('naver-auth-banner').classList.contains('hidden'), '만료되면 경고 표시');
  $('naver-auth-settings').click(); await idle();
  ok(!$('page-settings').classList.contains('hidden') && !$('settings-section-download').classList.contains('hidden'), '버튼이 네이버 쿠키 설정으로 이동');
  run('loadNaverCookieStatus()'); await idle();
  ok($('naver-cookie-status').textContent.includes('만료'), '설정에도 만료 표시');
  expired = false;
  run('refreshWorkflowStatus()'); await idle();
  ok($('naver-auth-banner').classList.contains('hidden'), '복구되면 경고 해제');
  done();
})();
