const {makeApp,idle,ok,done}=require('./harness');
(async()=>{
  const state={
    download_busy:true,
    progress:{state:'success',title:'완료된 이전 작업',total:2,completed:2},
    queue:[
      {platform:'naver',title_id:'1',title:'현재 실행 작품',state:'running'},
      {platform:'naver',title_id:'2',title:'다음 대기 작품',state:'queued'},
      {platform:'kakao',title_id:'3',title:'완료된 대기열 찌꺼기',state:'success'},
      {platform:'naver',title_id:'4',title:'마지막 대기 작품',state:'queued'},
      {platform:'kakao',title_id:'5',title:'실패한 이전 작업',state:'error'},
    ],
    subscriptions:[
      {platform:'naver',title_id:'1',title:'현재 실행 작품',status:'running',downloaded_count:3,scope:{mode:'all'}},
      {platform:'naver',title_id:'2',title:'다음 대기 작품',status:'queued',downloaded_count:10,queue_position:2,scope:{mode:'latest',latest_count:1}},
      {platform:'naver',title_id:'6',title:'이미 받은 구독 작품',status:'available',downloaded_count:200,scope:{mode:'all'},last_downloaded_no:198,latest_episode_no:200,
        last_episode:{episode_no:198,subtitle:'198화',downloaded_at:'2026-11-26T18:00:05+00:00'},last_result:{outcome:'up_to_date',received:0,at:'2026-11-28T18:00:00+00:00'}},
      {platform:'kakao',title_id:'7',title:'기다무 작품',status:'available',downloaded_count:12,scope:{mode:'all'},waitfree_next_at:'2099-01-01T00:00:00+00:00',
        waitfree_left:5,rental_left:2,waitfree_last_at:'2099-01-01T12:00:00+00:00',waitfree_counted_at:'2026-11-28T18:00:11+00:00',
        last_result:{outcome:'waitfree_waiting',received:1,at:'2026-11-28T18:00:11+00:00'}},
    ],
  };
  const {w,run,calls}=makeApp({'/api/workflow/status':state,'/api/naver-list':[]});await idle();
  const $=id=>w.document.getElementById(id);
  ok($('page-downloads').classList.contains('hidden')&&$('workflow-overview').classList.contains('hidden'),'기본 수집 화면에 다운로드 현황을 노출하지 않음');
  w.document.querySelector('[data-page="downloads"]').click();await idle();
  ok(!$('page-downloads').classList.contains('hidden')&&!$('workflow-overview').classList.contains('hidden'),'전용 다운로드 현황 탭에서만 패널 표시');
  const items=[...$('workflow-queue').querySelectorAll('li')];
  ok(items.length===2&&items[0].textContent.includes('다음 대기 작품')&&items[1].textContent.includes('마지막 대기 작품'),'실행·완료·실패 작업은 제외하고 실제 대기 순서만 표시');
  ok(!$('workflow-queue').textContent.includes('이미 받은')&&!$('workflow-queue').textContent.includes('현재 실행')&&!$('workflow-queue').textContent.includes('완료된'),'구독 작품과 완료·진행 내역이 대기열에 섞이지 않음');
  ok(items[0].textContent.includes('다음 대기 작품'),'이미 받은 파일이 있어도 새 다운로드 작업이 실제 대기 중이면 유지');
  ok($('workflow-progress-heading').textContent==='실행 중인 작업'&&$('workflow-progress-detail').textContent.includes('현재 실행 작품')&&!$('workflow-progress-detail').textContent.includes('완료된 이전 작업'),'현재 실행 작업을 지난 완료 결과와 구분');
  ok($('workflow-subscription-panel').open&&$('workflow-subscription-panel').contains($('workflow-subscriptions'))&&$('workflow-subscription-panel').querySelector('summary').textContent==='구독 작품 현황','구독 작품 현황은 열린 채로 보임');
  const rows=[...$('workflow-subscriptions').querySelectorAll('tbody tr')];
  const status=title=>rows.find(tr=>tr.querySelector('strong').textContent===title);
  ok(status('이미 받은 구독 작품').querySelector('.workflow-status').textContent==='2개 안 받음'&&status('이미 받은 구독 작품').dataset.tone==='danger'&&status('이미 받은 구독 작품').textContent.includes('198화'),'네이버 작품: 안 받은 무료 회차 수를 빨간 상태로, 마지막으로 받은 회차를 표시');
  ok(status('기다무 작품').querySelector('.workflow-status').textContent==='기다무 대기'&&status('기다무 작품').querySelector('.workflow-col-next').textContent.startsWith('기다무 충전 '),'카카오 작품: 기다무 대기 상태와 다음 충전 시각');
  ok(rows[0].dataset.tone==='danger'&&rows[rows.length-1].dataset.tone==='warn','손볼 작품이 먼저, 기다리는 작품이 뒤에 온다');
  const summary=$('workflow-subscriptions').querySelector('.workflow-overview-summary').textContent;
  const remaining=status('기다무 작품').querySelector('.workflow-col-next .workflow-cell-note')?.textContent||'';
  ok(remaining.startsWith('기다무 5회 남음 · 대여권 2회 · 끝 ')&&remaining.endsWith(' 기준'),'기다무 작품의 다음 칸에 남은 회차·끝나는 시각·센 시각');
  ok(!status('이미 받은 구독 작품').querySelector('.workflow-col-next .workflow-cell-note'),'남은 회차를 모르는 작품엔 줄을 붙이지 않음');
  ok(summary.includes('구독 4개')&&summary.includes('확인 필요 1')&&summary.includes('받는 중·대기열 2')&&summary.includes('기다무 대기 1'),'맨 위 요약에 상태별 개수');
  ok($('workflow-subscriptions').textContent.includes('이미 받은 구독 작품')&&$('workflow-subscriptions').textContent.includes('대기열 1번째'),'구독 관리 기능을 유지하고 실제 대기 순번을 표시');
  run('Object.keys(pageLoaders).filter(p=>p!=="downloads").forEach(p=>pageLoaders[p]=()=>{});');
  for(const button of w.document.querySelectorAll('.main-tab')){
    if(button.dataset.page==='downloads')continue;
    button.click();await idle();
    ok($('workflow-overview').classList.contains('hidden')&&$('page-downloads').classList.contains('hidden')&&!$('page-'+button.dataset.page).classList.contains('hidden'),button.textContent+': 다운로드 현황 없이 해당 화면만 표시');
  }
  w.document.querySelector('[data-page="downloads"]').click();await idle();
  $('workspace-library').click();await idle();
  ok($('workflow-overview').classList.contains('hidden'),'내 서재에도 다운로드 패널을 표시하지 않음');
  $('workspace-collection').click();await idle();
  ok(!$('page-downloads').classList.contains('hidden'),'수집으로 돌아오면 선택했던 다운로드 탭 복원');
  run('renderWorkflowStatus({queue:[],progress:{state:"success",title:"방금 완료한 작품",total:1,completed:1},subscriptions:[{title:"완료 작품",platform:"naver",title_id:"9",downloaded_count:1,status:"available",scope:{mode:"all"}}]});');
  ok(!$('workflow-queue').querySelector('li')&&$('workflow-queue').textContent.includes('대기 작업이 없습니다'),'대기 작업이 없으면 완료 작품 대신 빈 대기열 안내');
  ok($('workflow-progress-heading').textContent==='최근 실행 결과'&&$('workflow-progress-detail').textContent.includes('방금 완료한 작품'),'완료 상태는 최근 결과로 명시');
  ok(!calls.some(c=>c.method==='POST'),'화면 이동과 표시 정리는 구독·파일·대기열을 변경하지 않음');
  done();
})();
