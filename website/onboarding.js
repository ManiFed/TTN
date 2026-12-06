/* "Get started": one screen to check your gear and download. The guiding is
   done by the setup window the installer opens, so nothing is repeated here.
   Opens from any [data-start] element or the #start URL. */
(function(){
  var URL_PKG='https://api.thetelescope.net/download/node-agent/macos';
  var MAIL='mailto:info@boundlessskies.org?subject=';

  var dlg=document.createElement('dialog');
  dlg.className='ob';
  dlg.setAttribute('aria-labelledby','ob-title');
  dlg.innerHTML='<div class="ob-main"><div class="ob-head"><button type="button" class="ob-x" aria-label="Close">×</button></div>'+
    '<div class="ob-body"><header><span class="ob-kicker">Get started</span><h2 id="ob-title" tabindex="-1">Download. We’ll guide the rest.</h2>'+
      '<p class="ob-lead">The installer opens a setup window that takes you through everything, step by step. No account to make.</p></header>'+
    '<div class="ob-cols"><div class="ob-need"><h3>Check you have</h3><ul>'+
      '<li>A Mac that can stay on overnight</li>'+
      '<li>A Seestar, DWARF, Celestron Origin or ASCOM / ALPACA setup</li>'+
      '<li>Your phone, with the telescope’s app</li>'+
      '<li>Your home Wi-Fi password</li></ul></div>'+
    '<div><a class="ob-get" href="'+URL_PKG+'">Download for macOS ↓</a>'+
      '<p>Open the downloaded file, click Continue, then Install.</p>'+
      '<p>DWARF and Origin are untested. Vaonis and Unistellar can’t be reached yet, and neither can Windows or Linux computers. '+
      '<a href="'+MAIL+'Tell%20me%20when%20my%20gear%20is%20supported">Tell us what you have</a>.</p></div></div></div></div>';
  document.body.appendChild(dlg);

  function open(){
    if(dlg.open) return;
    dlg.showModal();
    document.documentElement.classList.add('ob-open');
    dlg.querySelector('#ob-title').focus({preventScroll:true});
  }

  dlg.addEventListener('close', function(){
    document.documentElement.classList.remove('ob-open');
    if(location.hash==='#start') history.replaceState(null,'',location.pathname+location.search);
  });
  dlg.querySelector('.ob-x').addEventListener('click', function(){ dlg.close(); });
  document.addEventListener('click', function(e){
    if(!e.target.closest('[data-start]')) return;
    e.preventDefault(); open();
  });
  addEventListener('hashchange', function(){ if(location.hash==='#start') open(); });
  if(location.hash==='#start') open();
})();
