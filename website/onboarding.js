/* "Get started" walkthrough: a chapter per screen, with a picture of what to expect.
   Opens from any [data-start] element or the #start URL. Progress is kept in
   localStorage because people leave the page to install things. */
(function(){
  var KEY='ttn-onboarding-5';
  var API='https://api.thetelescope.net/download/node-agent/';
  var MAIL='mailto:info@boundlessskies.org?subject=';
  // macOS only for the time being; everyone else is sent to the email list.

  var state={step:0, scope:'', computer:/Windows/.test(navigator.userAgent)?'other':'', assistant:'claude', have:'', name:''};
  try{ Object.assign(state, JSON.parse(localStorage.getItem(KEY))||{}); }catch(e){}
  function save(){ try{ localStorage.setItem(KEY, JSON.stringify(state)); }catch(e){} }

  function choices(name, legend, options){
    return '<fieldset><legend>'+legend+'</legend><div class="ob-choices">'+options.map(function(o){
      return '<label class="ob-choice"><input type="radio" name="'+name+'" value="'+o[0]+'"'+(state[name]===o[0]?' checked':'')+'>'+
        '<span>'+o[1]+(o[2]?'<small>'+o[2]+'</small>':'')+'</span></label>';
    }).join('')+'</div></fieldset>';
  }
  function usesChatGPT(){ return state.assistant==='chatgpt'; }
  function assistantName(){ return usesChatGPT() ? 'ChatGPT' : 'Claude'; }

  function esc(t){ return String(t).replace(/[&<>"]/g, function(c){ return '&#'+c.charCodeAt(0)+';'; }); }
  function firstName(){ return esc(state.name.trim()); }
  function hi(before, after){ return firstName() ? before+', '+firstName()+after : before+after; }

  function say(words){ return '<span class="ob-say"><span>“'+words+'”</span><button type="button" class="ob-copy" data-copy="'+words+'">Copy</button></span>'; }
  function button(url, label){ return '<a class="ob-get" target="_blank" rel="noopener" href="'+url+'">'+label+'</a>'; }
  // Numbered rows: [what to do, detail underneath]
  function steps(rows){
    return '<ol class="ob-list">'+rows.map(function(r,i){
      return '<li style="--i:'+i+'"><b>'+r[0]+'</b>'+(r[1]?'<div>'+r[1]+'</div>':'')+'</li>';
    }).join('')+'</ol>';
  }

  // ── Pictures: simple drawings of what to look for, not screenshots ──
  function figure(art, caption){ return '<figure class="ob-fig"><div class="ob-art" aria-hidden="true">'+art+'</div><figcaption>'+caption+'</figcaption></figure>'; }
  function win(title, inner){ return '<div class="ob-win"><div class="ob-dots"><i></i><i></i><i></i><span>'+title+'</span></div>'+inner+'</div>'; }
  var WIFI='<svg viewBox="0 0 260 200" fill="none" stroke-width="1.5" stroke-linecap="round">'+
    '<path d="M130 62 56 140M130 62l74 78" stroke="#8FD9FF" stroke-dasharray="2 7" class="ob-flow"/>'+
    '<circle cx="130" cy="48" r="22" stroke="#8FD9FF"/><path d="M119 46q11-10 22 0M124 52q6-5 12 0" stroke="#8FD9FF"/><circle cx="130" cy="57" r="1.5" fill="#8FD9FF"/>'+
    '<g stroke="#F2F5FF"><path d="m36 150 34-18M40 158l34-18-8-14-34 18zM54 154l-10 24M54 154l12 24"/><rect x="180" y="136" width="48" height="31" rx="3"/><path d="M172 174h64"/></g>'+
    '<g fill="#8b93a8" font-size="10" text-anchor="middle" letter-spacing="1.5"><text x="130" y="16">HOME WI-FI</text><text x="54" y="194">TELESCOPE</text><text x="204" y="194">MAC</text></g></svg>';
  var STARS=(function(){ var o=''; for(var i=0;i<44;i++) o+='<i style="left:'+(i*37%100)+'%;top:'+(i*61%100)+'%;animation-delay:'+(i%7*.4)+'s"></i>'; return '<div class="ob-stars" aria-hidden="true">'+o+'</div>'; })();

  function chapter(name, title, lead, left, right){
    return {name:name, html:function(){
      return '<header><span class="ob-kicker">'+name+'</span><h2 id="ob-title" tabindex="-1">'+title+'</h2><p class="ob-lead">'+lead+'</p></header>'+
        '<div class="ob-cols"><div>'+left+'</div>'+(right||'')+'</div>';
    }};
  }

  var WELCOME={name:'Welcome', next:'Begin', html:function(){
    return STARS+'<header><span class="ob-kicker">The founding network</span><h2 id="ob-title" tabindex="-1">We’re really glad<br>you’re here.</h2>'+
      '<p class="ob-lead">Your telescope is about to start doing real science on clear nights, while you sleep.</p></header>'+
      '<div class="ob-cols"><div><label class="ob-name">What should we call you?'+
      '<input type="text" maxlength="30" autocomplete="given-name" placeholder="Your first name (optional)" value="'+esc(state.name)+'"></label></div>'+
      '<div class="ob-need"><h3>Have these nearby</h3><ul><li>Your telescope</li><li>Your phone, with the telescope’s app</li><li>A Mac that can stay on overnight</li><li>Your home Wi-Fi password</li></ul></div></div>';
  }};

  // How each telescope joins home Wi-Fi. Menu names come from the makers' help
  // pages and can shift between app versions.
  var SCOPES={
    seestar:{app:'Seestar', steps:[
      ['Turn on your Seestar','Give it a minute to finish starting up.'],
      ['Connect in the Seestar app','Join the telescope the way you usually do.'],
      ['Open Wi-Fi settings','Tap “Me”, then “Wi-Fi”. In some versions, tap the telescope’s name at the top instead.'],
      ['Turn on Station Mode','Pick your home network, type its password and tap “Connect”.'],
      ['Stay on your home Wi-Fi','Don’t rejoin the Seestar’s own network afterwards.']],
      note:'The app can say “connected” while the telescope is still on its own network. Station Mode has to be on.'},
    dwarf:{app:'DWARFLAB', steps:[
      ['Turn on your DWARF','Then open the DWARFLAB app and tap Connect.'],
      ['Open the connection settings','Go to Settings, then “Connection Settings”.'],
      ['Turn on STA Mode','STA is DWARF’s name for Station Mode.'],
      ['Join your home Wi-Fi','Pick your network and type its password.'],
      ['Connect again','Go back to the home screen and tap Connect.']],
      note:'We haven’t tested DWARF with TTN yet. Tell us how it goes.'},
    origin:{app:'Celestron Origin', steps:[
      ['Turn on your Origin','Open its app on your phone.'],
      ['Connect directly first','Join the network starting “Origin-” when the app asks.'],
      ['Open Wi-Fi settings','Go to Settings, then “Telescope Wi-Fi Settings”.'],
      ['Add your home network','Under “Wi-Fi Networks Visible to Telescope”, tap yours and enter its password.'],
      ['Switch over','Tap it under your saved networks, and let the app reconnect.']],
      note:'We haven’t tested Origin with TTN yet. Tell us how it goes.'},
    alpaca:{steps:[
      ['Power up your rig','Mount, camera and anything that drives them.'],
      ['Start your ALPACA server','Leave it running.'],
      ['Check the network','It must be on the same home network as your Mac.']],
      note:'Your rig and your Mac need to be able to see each other.'}
  };
  // These can't join a home network, so the Mac has no way to reach them.
  function unsupported(){ return state.scope==='vaonis' || state.scope==='unistellar'; }

  var SETUP={name:'Your setup', ready:function(){
      return state.scope==='none' || unsupported() || state.computer==='other' || !!(state.scope && state.computer && state.have);
    }, html:function(){
    var ai=assistantName(), stop=state.scope==='none' || unsupported();
    return '<header><span class="ob-kicker">Your setup</span><h2 id="ob-title" tabindex="-1">'+hi('Tell us what you have','')+'.</h2>'+
      '<p class="ob-lead">We’ll only show you the instructions that apply.</p></header>'+
      choices('scope','Your telescope',[
        ['seestar','ZWO Seestar'],['dwarf','DWARFLAB DWARF'],['origin','Celestron Origin'],['vaonis','Vaonis','Vespera, Stellina'],
        ['unistellar','Unistellar'],['alpaca','ASCOM / ALPACA'],['none','Not yet']])+
      (stop?'':choices('computer','The computer that stays on at night',[
        ['mini','Mac mini, iMac or Studio'],['book','MacBook'],['other','Not a Mac']])+
      (state.computer==='other'?'':choices('assistant','The assistant you’ll talk to',[['claude','Claude'],['chatgpt','ChatGPT']])+
        choices('have','Is the '+ai+' desktop app already on that Mac?',[['yes','Yes, I have it'],['no','Not yet']])));
  }};

  var NO_SCOPE={name:'Talk to us', next:'Close', html:function(){
    return '<header><span class="ob-kicker">No telescope yet</span><h2 id="ob-title" tabindex="-1">You still belong here.</h2>'+
      '<p class="ob-lead">If you need gear or funding help, we want to hear from you.</p></header>'+
      button(MAIL+'I%20want%20to%20join%20the%20founding%20network','Email the founding network')+'<p>info@boundlessskies.org</p>';
  }};
  var NO_WIFI={name:'Not yet supported', next:'Close', html:function(){
    return '<header><span class="ob-kicker">Your telescope</span><h2 id="ob-title" tabindex="-1">Not this one, yet.</h2>'+
      '<p class="ob-lead">Your telescope makes its own Wi-Fi and can’t join yours, so the software can’t reach it. Leave us a note and we’ll tell you if that changes.</p></header>'+
      button(MAIL+'My%20telescope%20is%20not%20supported%20yet','Email us')+'<p>info@boundlessskies.org</p>';
  }};
  var NO_MAC={name:'Mac only', next:'Close', html:function(){
    return '<header><span class="ob-kicker">Your computer</span><h2 id="ob-title" tabindex="-1">Mac only, for now.</h2>'+
      '<p class="ob-lead">Leave us a note and we’ll tell you when yours is supported.</p></header>'+
      button(MAIL+'Tell%20me%20when%20other%20computers%20are%20supported','Email us')+'<p>info@boundlessskies.org</p>';
  }};

  // Every screen for the answers given so far, in order.
  function screens(){
    var list=[WELCOME, SETUP];
    if(state.scope==='none') return list.concat(NO_SCOPE);
    if(state.computer==='other') return list.concat(NO_MAC);
    if(unsupported()) return list.concat(NO_WIFI);
    var gpt=usesChatGPT(), ai=assistantName(), scope=SCOPES[state.scope]||SCOPES.seestar;

    list.push(chapter('Telescope Wi-Fi','Bring your telescope home.','It has to share a network with your Mac, or your Mac can’t see it.',
      steps(scope.steps.concat([['Check your Mac','Click the Wi-Fi symbol, top right. It should show your home network.']])),
      figure(WIFI,scope.note)));

    // Desktop Macs need nothing: the installer turns off sleep while plugged in.
    if(state.computer==='book') list.push(chapter('Stay awake','Let your MacBook keep watch.','The installer stops it sleeping while it’s plugged in. You only need to do two things.',
      steps([
        ['Plug it into power','And leave it plugged in overnight.'],
        ['Leave the lid open','Closing it can put the MacBook to sleep. The screen can still turn off.']
      ])));

    if(state.have!=='yes') list.push(chapter('Your assistant','Meet '+ai+'.','This is how you’ll run your telescope: by asking, in plain English.',
      steps([
        ['Download the desktop app',button(gpt?'https://chatgpt.com/download':'https://claude.ai/download','Download '+ai+' ↗')],
        ['Open the file','You’ll find it in your Downloads folder.'],
        ['Move it to Applications','Drag it across if you’re asked to.'],
        ['Open it and sign in','Do this before installing the telescope software.']
      ]),
      figure('<div class="ob-drag"><span class="ob-app">'+ai.charAt(0)+'</span><b>→</b><span class="ob-folder">Applications</span></div>','Use the desktop app. A website in your browser can’t reach your telescope.')));

    var install=[
      ['Download the installer',button(API+'macos','Download for macOS ↓')],
      ['Open it','TelescopeNetNode-macOS.pkg, in Downloads.'],
      ['Click Continue, then Install','Enter your Mac password when asked.'],
      ['Close the installer','Once it says it succeeded.']
    ];
    install.push(['Restart '+ai,'Press ⌘ Q to quit, then open it again.']);
    list.push(chapter('Telescope software','Give your telescope a voice.','One installer. It connects itself to '+ai+(state.computer==='mini'?' and keeps your Mac awake, so there are no settings to change.':'.'),
      steps(install),
      figure(win('Install The Telescope Net','<div class="ob-pkg"><span></span><div><u></u><u></u><u></u></div></div><div class="ob-fake">Continue</div>'),'Quitting matters: '+ai+' only notices your telescope when it starts.'+(gpt?' Use the current ChatGPT desktop app; older versions won’t see it.':''))));

    list.push(chapter('First words',hi('Now say hello','')+'.','Start a new chat'+(gpt?' that can use tools on your computer':'')+' and send the first message below.',
      steps([
        ['Ask to be set up',say('set up my telescope')],
        ['Allow telescope-net','If '+ai+' asks permission, read the request first.'],
        ['Make your free account','Open the sign-in link it gives you, then send:'+say('done')],
        ['Accept the star catalog',state.scope==='alpaca'?'It will suggest which size.':'The smaller one.'],
        ['Wait for “online”','It tells you what’s happening at each point.']
      ]),
      figure(win(ai,'<div class="ob-chat"><p class="me">set up my telescope</p><p>Looking for your telescope on your network…</p><span class="ob-typing"><i></i><i></i><i></i></span></div>'),'An illustration. The replies you get will be worded differently. Stuck? <a href="'+MAIL+'Help%20setting%20up">Email us</a>.')));
    list[list.length-1].next='My telescope is online';

    list.push({name:'Welcome aboard', next:'Finish', html:function(){
      return STARS+'<header><span class="ob-kicker">Welcome aboard</span><h2 id="ob-title" tabindex="-1">'+hi('You’re part of it','')+'.</h2>'+
        '<p class="ob-lead">A telescope that sat idle can now help catch the sky changing.</p></header>'+
        '<div class="ob-cols"><div class="ob-card"><span>Founding observer</span><strong>'+(firstName()||'You')+'</strong>'+
        '<small>The Telescope Net · '+new Date().toLocaleDateString(undefined,{year:'numeric',month:'long',day:'numeric'})+'</small></div>'+
        '<div class="ob-need"><h3>Tonight</h3><ul><li>Put the telescope where it can see the sky</li><li>Keep it powered and on Wi-Fi</li><li>Leave your Mac on</li></ul>'+say('what’s the plan tonight?')+'</div></div>';
    }});
    return list;
  }

  var dlg=document.createElement('dialog');
  dlg.className='ob';
  dlg.setAttribute('aria-labelledby','ob-title');
  dlg.innerHTML='<aside class="ob-rail"><div class="ob-brand">TTN <span>Setup</span></div><ol></ol><p>Your place is saved.<br>Leave and come back any time.</p></aside>'+
    '<div class="ob-main"><div class="ob-head"><div class="ob-bar" aria-hidden="true"><i></i></div><button type="button" class="ob-x" aria-label="Close">×</button></div>'+
    '<div class="ob-body"></div>'+
    '<div class="ob-foot"><button type="button" class="ob-back">← Back</button><span class="ob-count" aria-live="polite"></span><button type="button" class="ob-next"></button></div></div>';
  document.body.appendChild(dlg);

  var $=function(s){ return dlg.querySelector(s); };
  var body=$('.ob-body'), back=$('.ob-back'), next=$('.ob-next');

  function render(){
    var list=screens();
    if(!(state.step>0 && state.step<list.length)) state.step=0;
    if(state.step>1 && !SETUP.ready()) state.step=1;
    var s=list[state.step];
    body.innerHTML='<div class="ob-step">'+s.html()+'</div>';
    body.scrollTop=0;
    $('.ob-rail ol').innerHTML=list.map(function(c,i){
      return '<li class="'+(i<state.step?'past':i===state.step?'now':'')+'"'+(i===state.step?' aria-current="step"':'')+'>'+c.name+'</li>';
    }).join('');
    $('.ob-count').textContent=(state.step+1)+' / '+list.length;
    $('.ob-bar i').style.width=(state.step+1)/list.length*100+'%';
    back.style.visibility=state.step?'visible':'hidden';
    next.textContent=s.next||'Continue';
    next.disabled=!!(s.ready && !s.ready());
  }

  function go(delta){
    dlg.classList.toggle('ob-back-dir', delta<0);
    state.step+=delta; save(); render();
    $('#ob-title').focus({preventScroll:true});
  }

  function open(){
    if(dlg.open) return;
    render(); dlg.showModal();
    document.documentElement.classList.add('ob-open');
    $('#ob-title').focus({preventScroll:true});
  }

  dlg.addEventListener('close', function(){
    document.documentElement.classList.remove('ob-open');
    if(location.hash==='#start') history.replaceState(null,'',location.pathname+location.search);
  });
  $('.ob-x').addEventListener('click', function(){ dlg.close(); });
  back.addEventListener('click', function(){ go(-1); });
  next.addEventListener('click', function(){
    // "Done" / "Close" end the walkthrough and start fresh next time.
    if(state.step===screens().length-1){
      state.step=0; save(); dlg.close();
    } else go(1);
  });

  // Answering a question re-renders in place, without replaying the slide.
  body.addEventListener('change', function(e){
    if(e.target.type!=='radio') return;
    var name=e.target.name, value=e.target.value;
    state[name]=value; save();
    var top=body.scrollTop;
    render();
    $('.ob-step').style.animation='none';
    body.scrollTop=top;
    $('input[name="'+name+'"][value="'+value+'"]').focus({preventScroll:true});
  });

  body.addEventListener('input', function(e){
    if(e.target.type==='text'){ state.name=e.target.value; save(); }
  });
  body.addEventListener('keydown', function(e){
    if(e.key==='Enter' && e.target.type==='text'){ e.preventDefault(); next.click(); }
  });

  body.addEventListener('click', function(e){
    var btn=e.target.closest('.ob-copy');
    if(!btn) return;
    var done=function(ok){ btn.textContent=ok?'Copied':'Select and copy'; };
    if(!navigator.clipboard) return done(false);
    navigator.clipboard.writeText(btn.getAttribute('data-copy')).then(function(){done(true);}, function(){done(false);});
  });

  document.addEventListener('click', function(e){
    var trigger=e.target.closest('[data-start]');
    if(!trigger) return;
    e.preventDefault(); open();
  });
  addEventListener('hashchange', function(){ if(location.hash==='#start') open(); });
  if(location.hash==='#start') open();
})();
