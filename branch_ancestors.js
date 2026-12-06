"use strict";
(() => {
  const host = document.getElementById('ancestor-tree');
  let selected = null;
  let version = 0;
  let occurrences = new Map();
  const el = (tag,text) => {const node=document.createElement(tag);if(text!==undefined)node.textContent=text;return node;};
  const term = () => {try{return decodeURIComponent(location.hash.slice(1));}catch{return '';}};

  async function parents(name) {
    const response = await fetch('/api/tree?'+new URLSearchParams({parent:name,direction:'parents'}));
    const data = await response.json();
    if (!response.ok) throw Error(data.error || 'Не удалось загрузить предков');
    return data.nodes;
  }

  function node(value,path,level,token) {
    const item = el('li');
    const cycle = path.includes(value.term);
    const row = el('span');
    const link = el('a',value.term);
    link.href='#'+encodeURIComponent(value.term);
    link.onclick=event=>event.stopPropagation();
    const label=el('small');
    row.append(link,document.createTextNode(' '),label);
    if(cycle) label.textContent='цикл';
    else {
      const copies=occurrences.get(value.term)||[];
      copies.push(label);occurrences.set(value.term,copies);
      if(copies.length>1) for(const copy of copies) copy.textContent='общий предок · '+copies.length+' пути';
    }
    if(value.parents && !cycle) {
      const details=el('details'),summary=el('summary'),list=el('ul');
      summary.append(row);details.append(summary,list);item.append(details);
      let loaded=false,loading=false;
      details.addEventListener('toggle',async()=>{
        if(!details.open||loaded||loading)return;
        loading=true;list.replaceChildren(el('li','Загрузка предков…'));
        try {
          const values=await parents(value.term);
          if(token!==version)return;
          list.replaceChildren(...values.map(value=>node(value,[...path,link.textContent],level+1,token)));
          loaded=true;
        } catch(error) {list.replaceChildren(el('li',error.message+' Сверните и раскройте для повтора.'));}
        finally{loading=false;}
      });
      if(level<2)details.open=true;
    } else item.append(row);
    return item;
  }

  async function refresh() {
    const current=term();
    if(current===selected)return;
    selected=current;const token=++version;occurrences=new Map();
    host.replaceChildren(el('p',current?'Загрузка всех родителей…':'Выберите запрос в дереве.'));
    if(!current)return;
    try {
      const values=await parents(current);
      if(token!==version)return;
      const list=el('ul');list.className='query-tree';
      list.append(...values.map(value=>node(value,[current],0,token)));
      host.replaceChildren(values.length?list:el('p','Предков нет: это начальная тема.'));
    }catch(error){if(token===version)host.replaceChildren(el('p',error.message));}
  }
  window.addEventListener('hashchange',refresh);
  document.getElementById('tree-refresh').addEventListener('click',()=>{selected=null;refresh();});
  refresh();
})();
