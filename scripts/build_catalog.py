"""Build a reproducible offline catalogue and SQLite database using Python 3 stdlib."""
import argparse, collections, csv, hashlib, io, json, math, shutil, sqlite3, zipfile
from pathlib import Path

HERE=Path(__file__).resolve().parent
parser=argparse.ArgumentParser()
parser.add_argument('--parts',type=Path,default=HERE.parent/'data_parts')
parser.add_argument('--output',type=Path,default=HERE.parent)
args=parser.parse_args()
OUT=args.output.resolve(); OUT.mkdir(parents=True,exist_ok=True)
def js(v): return json.dumps(v,ensure_ascii=False,separators=(',',':'),allow_nan=False)
def text_value(v):
    if v is None:return None
    if isinstance(v,str):return v
    return js(v)
def num(v):return float(v) if isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) else None

data={'sources':[],'entities':[],'operations':[],'relationships':[],'crawl_targets':[],'issues':[]}
part_paths=sorted(args.parts.glob('*_harvest.json'))
for p in part_paths:
    part=json.loads(p.read_text(encoding='utf-8'))
    for key in data:
        data[key].extend(part.get(key,part.get('curation_issues',[]) if key=='issues' else []))
if not data['entities']:raise ValueError('No harvested entities found')

# Deduplicate identical identifiers only. Different source editions remain separate.
for key in ['sources','entities','operations']:
    unique={}
    for item in data[key]:
        if item['id'] in unique and unique[item['id']]!=item:raise ValueError(f'Conflicting ID {item["id"]}')
        unique[item['id']]=item
    data[key]=list(unique.values())
sources={s['id']:s for s in data['sources']}
entities={e['id']:e for e in data['entities']}
def src_ids(raw):
    if raw is None:return []
    if isinstance(raw,str):return [raw]
    if isinstance(raw,dict):return src_ids(raw.get('source_ids',raw.get('source_id')))
    return list(dict.fromkeys(raw))

for s in data['sources']:
    for key,default in [('title',s['id']),('publisher',''),('source_kind','manufacturer_catalog'),('accessed','2026-12-13')]:
        s.setdefault(key,default)
    if not s.get('title','').strip():raise ValueError(f'Missing source title {s["id"]}')
    if not s.get('url','').startswith(('https://','http://')):raise ValueError(f'Invalid source URL {s["id"]}')
for e in data['entities']:
    for key,default in [('variant',''),('market','РФ'),('category',''),('notes',''),('specs',{}),('field_sources',{})]:
        e.setdefault(key,default)
    if not isinstance(e['notes'],str):e['notes']=' '.join(map(str,e['notes']))
    e['source_ids']=src_ids(e.get('source_ids'))
    if not e['source_ids']:raise ValueError(f'Entity without source {e["id"]}')
    for sid in e['source_ids']:
        if sid not in sources:raise ValueError(f'Missing source {sid}')
    if not e.get('model') or not e.get('brand'):raise ValueError(f'Missing identity {e["id"]}')
    for k,v in e['specs'].items():
        if v is None:continue
        refs=src_ids(e['field_sources'].get(k,e['source_ids']))
        if not refs:raise ValueError(f'Empty field sources {e["id"]}.{k}')
        for sid in refs:
            if sid not in sources:raise ValueError(f'Field source {sid} for {e["id"]}.{k}')
        e['field_sources'][k]=refs
    if e['type'] not in ['machine','engine','equipment','transmission']:raise ValueError(e['type'])
    for j,conflict in enumerate(e.get('conflicts',[]),1):
        description=conflict if isinstance(conflict,str) else js(conflict)
        data['issues'].append({'id':f'{e["id"]}_CONFLICT_{j}','entity_id':e['id'],
          'type':'source_conflict','description':description})

# Only already supported relationships are accepted, never guessed from a model name.
for i,r in enumerate(data['relationships'],1):
    r.setdefault('id',f'REL_{i:04}')
    for name in ['from_id','to_id']:
        if r.get(name) not in entities:raise ValueError(f'Broken relationship {r}')
    r['source_ids']=src_ids(r.get('source_ids'))
    if not r['source_ids']:raise ValueError(f'Relationship without evidence {r}')
    if any(sid not in sources for sid in r['source_ids']):raise ValueError(f'Unknown relationship source {r}')
for o in data['operations']:
    for k in ['machine_id','equipment_id']:
        if o.get(k) and o[k] not in entities:raise ValueError(f'Broken operation {o["id"]} {k}')
    o.setdefault('name',o.get('operation','Рабочая операция'))
    o.setdefault('fuel_status','missing')
    if o['fuel_status']=='not_published':o['fuel_status']='missing'
    if o['fuel_status'] in ['normative','estimated','calculated']:
        o['fuel_is_approximate']=True
        o.setdefault('fuel_quality_warning',{'normative':'Ориентировочно — норматив, не замер','estimated':'Неточно — модельная оценка','calculated':'Ориентировочно — расчёт'}[o['fuel_status']])
        if not o.get('fuel_quality_warning'):raise ValueError(f'Missing approximation warning {o["id"]}')
    if o['fuel_status']=='measured' and o.get('machine_id')=='SP-M-JD6120M':
        o.setdefault('fuel_time_basis','Стендовый час испытания ВОМ')
    o['source_ids']=src_ids(o.get('source_ids'))
    if not o['source_ids']:raise ValueError(f'Operating mode without source {o["id"]}')
    if not isinstance(o.get('notes',''),str):o['notes']=' '.join(map(str,o['notes']))
    for sid in o['source_ids']:
        if sid not in sources:raise ValueError(f'Unknown operation source {sid}')
    a,b=o.get('fuel_l_h_min'),o.get('fuel_l_h_max')
    if a is not None and num(a) is None:raise ValueError(f'Non-numeric fuel {o["id"]}')
    if b is not None and num(b) is None:raise ValueError(f'Non-numeric fuel {o["id"]}')
    if a is not None and b is not None and a>b:raise ValueError(f'Reversed fuel range {o["id"]}')
    if any(v is not None and v<0 for v in (a,b)):raise ValueError(f'Negative fuel {o["id"]}')
    if (a is not None or b is not None) and not o.get('fuel_time_basis',o.get('time_basis')):raise ValueError(f'Missing fuel time basis {o["id"]}')
    if o.get('power_value_type')=='upper_bound':o.setdefault('power_kw_max',o.get('power_kw'))
    if o.get('power_basis')=='upper_limit_at_pump_shaft':
        o['power_value_type']='upper_bound';o.setdefault('power_kw_max',o.get('power_kw'))
    if a is not None or b is not None:
        o.setdefault('measurement_type','single_test_point' if a==b else 'reported_range')

data['entities'].sort(key=lambda e:(e['brand'].casefold(),e['model'].casefold(),e['variant']))
units={'displacement_l':'л','power_kw':'кВт','power_hp_source':'единица источника','rated_rpm':'об/мин',
'torque_nm':'Н·м','torque_rpm':'об/мин','power_consumed_kw':'кВт','power_consumed_hp':'метрическая л.с.',
'flow_l_min':'л/мин','flow_l_s':'л/с','pressure_bar':'бар','pressure_mpa':'МПа','shaft_rpm':'об/мин',
'pump_flow_max_l_min':'л/мин','hydraulic_relief_pressure_mpa':'МПа','bsfc_min_g_kwh':'г/(кВт·ч)',
'bsfc_g_kwh_max':'г/(кВт·ч)','operating_power_kw':'кВт','net_power_kw':'кВт','gross_power_kw':'кВт',
'recommended_carrier_power_hp_min':'л.с.','recommended_carrier_power_hp_max':'л.с.','width_m':'м',
'head_m':'м','vacuum_capacity_m3_h':'м³/ч','pto_rpm':'об/мин','torque_rpm_min':'об/мин','torque_rpm_max':'об/мин',
 'working_speed_km_h':'км/ч','fuel_l_h_min':'л/ч','fuel_l_h_max':'л/ч',
 'power_consumed_kw_max':'кВт','power_kw_max':'кВт','power_kw_min':'кВт',
 'specific_fuel_consumption_g_kwh':'г/(кВт·ч)','pto_power_kw':'кВт','power_consumed_hp_max':'метрическая л.с.'}

# Add a usable source queue; a discovered URL is never labelled as fully crawled.
source_urls={s['url'] for s in data['sources']}
for target in data['crawl_targets']:
    target.setdefault('notes',target.get('purpose',''))
    target.setdefault('status','extracted' if target.get('url') in source_urls else 'discovered')
    if 'tehpol.com/upload/iblock/087/' in target.get('url',''):
        target['status']='unavailable'
    if target['status']=='extracted':
        target['notes']+=' Извлечены выбранные сведения; полный обход документа или сайта не заявлен.'
existing={t.get('url') for t in data['crawl_targets']}
for s in data['sources']:
    if s['url'] not in existing:
        data['crawl_targets'].append({'url':s['url'],'publisher':s['publisher'],'status':'extracted',
          'notes':'Извлечены выбранные технические характеристики. Не означает полный обход сайта.'})
        existing.add(s['url'])

# Explicit unresolved differences already documented during extraction.
for entity_id in ['RT_KM_026','SP-M-T25-1','SP-M-T25-3']:
    if entity_id in entities:
        e=entities[entity_id]
        data['issues'].append({'id':entity_id+'_EDITION_DIFFERENCE','entity_id':entity_id,
            'type':'edition_or_variant_difference','description':e['notes']})
for o in data['operations']:
    if o.get('power_basis')=='source_range_ambiguous':
        data['issues'].append({'id':o['id']+'_AMBIGUOUS_POWER','entity_id':o.get('equipment_id'),
            'type':'ambiguous_source_power','description':'Неоднозначная запись мощности в заводском источнике; числовая мощность режима оставлена незаполненной. '+o.get('notes','')})

known_specs=sum(v is not None for e in data['entities'] for v in e['specs'].values())
fuel_ops=[o for o in data['operations'] if o.get('fuel_l_h_min') is not None or o.get('fuel_l_h_max') is not None]
counts=dict(collections.Counter(e['type'] for e in data['entities']))
coverage={field:sum(e['specs'].get(field) is not None for e in data['entities']) for field in
 ['engine_model','displacement_l','power_kw','rated_rpm','torque_nm','torque_rpm','transmission_model',
 'transmission_type','gears_forward','gears_reverse','final_drive_ratio','power_consumed_kw','pto_rpm']}
documents=len({s['url'].split('#')[0] for s in data['sources']})
index_cards=sum(e.get('detail_level')=='model_index' for e in data['entities'])
data['meta']={'schema_version':'1.1.0','dataset_version':'2026-12-13.2','title':'Каталог техники и рабочих режимов для рынка РФ',
 'collected_at':'2026-12-13','market':'РФ','scope':'Проверенный стартовый массив открытых технических источников; не полный реестр рынка.',
 'counts':{'entities':len(data['entities']),'sources':len(sources),'documents':documents,'model_index_cards':index_cards,'normative_reference_cards':sum(e.get('detail_level')=='normative_reference' for e in data['entities']),'specifications':known_specs,
 'operations':len(data['operations']),'fuel_observations':len(fuel_ops),'relationships':len(data['relationships']),**counts},
 'field_coverage':coverage,'units':units,
 'limitations':['Обнаружение модели не подтверждает наличие в продаже в РФ на дату сбора.',
 'Архивные и современные исполнения не объединяются автоматически.',
 'Мощность для выбора трактора отделена от потребляемой мощности агрегата.',
 'Расход топлива хранится только с режимом, основанием и источником. Пропуск не равен нулю.',
 'Международные испытания выделены как справочные примеры и скрыты в фильтре РФ.',
 'Часть технических PDF прочитана через поисковые извлечения. Полные копии документов в поставку не включены.']}

def filled(value):return value is not None and value!='' and value!=[] and value!={}
def has_any(e,keys):return any(filled(e['specs'].get(k)) for k in keys)
machines=[e for e in data['entities'] if e['type']=='machine']
equipment=[e for e in data['entities'] if e['type']=='equipment']
engines=[e for e in data['entities'] if e['type']=='engine']
field_groups=[]
for group,items,requirements in [
 ('Машины',machines,[('Модель ДВС',['engine_model']),('Объём ДВС',['displacement_l']),
 ('Мощность ДВС',['power_kw','power_hp_source']),('Обороты номинальной мощности',['rated_rpm']),
 ('Крутящий момент',['torque_nm']),('Обороты крутящего момента',['torque_rpm','torque_rpm_min','torque_rpm_max']),
 ('Тип или модель КПП',['transmission_type','transmission_model']),('Передачи вперёд',['gears_forward']),
 ('Передачи назад',['gears_reverse']),('Передаточные числа КПП прямо в карточке',['gear_ratios_forward']),
 ('Точное значение главной передачи',['final_drive_ratio'])]),
 ('Оборудование',equipment,[('Потребляемая мощность или её верхний предел',['power_consumed_kw','power_consumed_kw_max','power_consumed_hp_max','power_consumed_hp']),
 ('Обороты вала или ВОМ',['shaft_rpm','shaft_rpm_max','pto_rpm'])]),
 ('Двигатели и калибровки',engines,[('Объём',['displacement_l']),('Мощность',['power_kw','power_hp_source']),('Крутящий момент',['torque_nm'])])]:
    for name,keys in requirements:
        field_groups.append({'label':group+' · '+name,'filled':sum(has_any(e,keys) for e in items),'total':len(items),'fields':keys})
field_groups.extend([
 {'label':'Режимы · мощность','filled':sum(o.get('power_kw') is not None for o in data['operations']),'total':len(data['operations']),'fields':['power_kw']},
 {'label':'Режимы · числовой расход л/ч','filled':len(fuel_ops),'total':len(data['operations']),'fields':['fuel_l_h_min','fuel_l_h_max']}])
international_ids={e['id'] for e in data['entities'] if 'международн' in e.get('market','').lower()}
data['meta']['quality']={
 'market_completeness':'unknown','market_denominator_defined':False,'all_fields_independently_rechecked':False,
 'raw_source_documents_archived':False,'field_groups':field_groups,
 'source_records_without_document_date':sum(not s.get('document_date') for s in data['sources']),
 'fuel_status_counts':dict(collections.Counter(o['fuel_status'] for o in fuel_ops)),
 'numeric_fuel_points':len(fuel_ops),'fuel_ranges':sum(o.get('fuel_l_h_min')!=o.get('fuel_l_h_max') for o in fuel_ops),
 'international_fuel_points':sum(o.get('machine_id') in international_ids or o.get('equipment_id') in international_ids for o in fuel_ops),
 'numeric_specification_fields':sum(isinstance(v,(int,float)) and not isinstance(v,bool) for e in data['entities'] for v in e['specs'].values()),
 'curation_issues':len(data['issues']),
 'structural_checks':{'summary':'Идентификаторы, источники заполненных полей, связи, временная база и границы расхода проверены сборщиком; целостность SQLite и внешние ключи проверены после записи.'},
 'verification_scope':'Структурная проверка всего массива и выборочная сверка источников. Это не сплошная независимая проверка технической правильности.'}

db=OUT/'catalog.sqlite'
if db.exists():db.unlink()
con=sqlite3.connect(db);con.executescript((HERE/'schema.sql').read_text())
for key,value in data['meta'].items():con.execute('INSERT INTO metadata VALUES (?,?)',(key,js(value)))
for s in data['sources']:
    con.execute('INSERT INTO sources VALUES (?,?,?,?,?,?,?,?,?,?)',(s['id'],s['title'],s['url'],s.get('publisher'),
      s.get('document_date'),s.get('locator'),s.get('accessed'),s['source_kind'],text_value(s.get('notes')),js(s)))
for e in data['entities']:
    con.execute('INSERT INTO entities VALUES (?,?,?,?,?,?,?,?,?)',(e['id'],e['type'],e['category'],e['brand'],e['model'],e['variant'],e['market'],e['notes'],js(e)))
    for sid in e['source_ids']:con.execute('INSERT INTO entity_sources VALUES (?,?)',(e['id'],sid))
    for key,value in e['specs'].items():
        if value is None:continue
        refs=src_ids(e['field_sources'].get(key,e['source_ids']))
        status='measured' if all(sources[s]['source_kind']=='test_report' for s in refs) else 'published'
        status=e.get('field_statuses',{}).get(key,status)
        c=con.execute('INSERT INTO specifications(entity_id,field_key,value_numeric,value_text,value_json,unit,value_status,source_locator) VALUES (?,?,?,?,?,?,?,?)',
          (e['id'],key,num(value),value if isinstance(value,str) else None,js(value),units.get(key),status,e.get('field_locators',{}).get(key)))
        for sid in refs:con.execute('INSERT INTO specification_sources VALUES (?,?)',(c.lastrowid,sid))
    if e['type']=='transmission':
        for direction,key in [('forward','gear_ratios_forward'),('reverse','gear_ratios_reverse')]:
            ratios=e['specs'].get(key)
            if isinstance(ratios,dict):pairs=ratios.items()
            elif isinstance(ratios,list):
                labels=e['specs'].get('gear_labels_'+direction,[])
                pairs=[(str(labels[i] if isinstance(labels,list) and i<len(labels) else i+1),v) for i,v in enumerate(ratios)]
            else:continue
            for label,ratio in pairs:
                if num(ratio) is not None:con.execute('INSERT INTO transmission_ratios(transmission_id,direction,gear_label,ratio,source_id) VALUES (?,?,?,?,?)',
                  (e['id'],direction,str(label),ratio,e['source_ids'][0]))
for r in data['relationships']:
    con.execute('INSERT INTO relationships VALUES (?,?,?,?,?,?)',(r['id'],r['from_id'],r['to_id'],r.get('type','related'),text_value(r.get('notes')),js(r)))
    for sid in r['source_ids']:con.execute('INSERT INTO relationship_sources VALUES (?,?)',(r['id'],sid))
for o in data['operations']:
    con.execute('INSERT INTO operating_modes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
      (o['id'],o.get('machine_id') or None,o.get('equipment_id') or None,o['name'],text_value(o.get('mode')),
       num(o.get('power_kw')),o.get('power_basis'),o.get('power_value_type'),num(o.get('power_kw_min')),num(o.get('power_kw_max')),
       num(o.get('engine_rpm')),num(o.get('equipment_rpm')),
       num(o.get('fuel_l_h_min')),num(o.get('fuel_l_h_max')),o['fuel_status'],o.get('fuel_time_basis',o.get('time_basis')),
       o.get('measurement_type'),o.get('fuel_scope'),int(bool(o.get('fuel_is_approximate'))),o.get('fuel_quality_warning'),
       o.get('fuel_relation'),o.get('fuel_value_type'),o.get('confidence'),o.get('notes'),js(o)))
    for sid in o['source_ids']:con.execute('INSERT INTO operating_mode_sources VALUES (?,?)',(o['id'],sid))
for i,issue in enumerate(data['issues'],1):
    con.execute('INSERT INTO curation_issues VALUES (?,?,?,?,?)',(issue.get('id',f'ISSUE_{i:04}'),issue.get('entity_id'),
      issue.get('type','source_conflict'),issue.get('description',issue.get('notes','Требуется проверка')),js(issue)))
for t in data['crawl_targets']:
    con.execute('INSERT INTO crawl_targets(url,publisher,status,notes,raw_json) VALUES (?,?,?,?,?)',
      (t['url'],t.get('publisher'),t.get('status','discovered'),text_value(t.get('notes')),js(t)))
con.commit()
assert con.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
assert not con.execute('PRAGMA foreign_key_check').fetchall()
assert con.execute('SELECT count(*) FROM specifications').fetchone()[0]==known_specs
con.close()

(OUT/'catalog.json').write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
payload=js(data).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
template=(HERE/'catalog.template.html').read_text(encoding='utf-8')
(OUT/'catalog.html').write_text(template.replace('__CATALOG_DATA__',payload),encoding='utf-8')

fields=['id','type','category','brand','model','variant','market','engine_model','displacement_l','power_kw','rated_rpm',
 'torque_nm','torque_rpm','transmission_model','transmission_type','gears_forward','gears_reverse','gear_ratios_forward',
 'gear_ratios_reverse','final_drive_ratio','power_consumed_kw','power_consumed_kw_max','power_consumed_relation',
 'pto_rpm','detail_level','notes','source_urls']
def csvsafe(v):
    s='' if v is None else (str(v) if isinstance(v,(str,int,float)) else js(v))
    return "'"+s if s[:1] in ['=','+','-','@'] else s
with (OUT/'catalog.csv').open('w',encoding='utf-8-sig',newline='') as f:
    w=csv.DictWriter(f,fieldnames=fields,delimiter=';');w.writeheader()
    for e in data['entities']:
        row={**e,**e['specs'],'source_urls':' | '.join(sources[s]['url'] for s in e['source_ids'])}
        w.writerow({k:csvsafe(row.get(k)) for k in fields})

mode_fields=['machine','equipment','operation_id','operation','mode','power_kw','power_basis','fuel_l_h_min','fuel_l_h_max',
 'fuel_relation','fuel_status','fuel_quality_warning','fuel_time_basis','fuel_scope','confidence','formula','assumptions','source_urls','notes']
with (OUT/'fuel_operations.csv').open('w',encoding='utf-8-sig',newline='') as f:
    w=csv.DictWriter(f,fieldnames=mode_fields,delimiter=';');w.writeheader()
    for o in data['operations']:
        name=lambda eid:entities[eid]['brand']+' '+entities[eid]['model'] if eid in entities else ''
        row={**o,'machine':name(o.get('machine_id')),'equipment':name(o.get('equipment_id')),
            'operation_id':o['id'],'operation':o['name'],'formula':o.get('calculation',{}).get('formula',''),
            'fuel_time_basis':o.get('fuel_time_basis',o.get('time_basis','')),
            'source_urls':' | '.join(sources[s]['url'] for s in o['source_ids'])}
        w.writerow({k:csvsafe(row.get(k)) for k in mode_fields})

readme=f'''# Каталог техники и рабочих режимов для РФ

Дата сборки: 13 декабря 2026. Версия 2026-12-13.2.

## Открыть

Откройте `catalog.html` двойным щелчком в современном браузере. Данные, оформление и код уже внутри файла. Сервер, установка базы и интернет для поиска не нужны. Ссылки на первоисточники открываются в интернете. HTML показывает снимок данных и не редактирует файл SQLite.

## Состав этой сборки

- {len(data['entities'])} карточек моделей и исполнений: {counts.get('machine',0)} машин, {counts.get('equipment',0)} единиц оборудования, {counts.get('engine',0)} двигателей, {counts.get('transmission',0)} трансмиссий.
- {known_specs} непустых полей характеристик, включая значения и текстовые уточнения. Это не число независимо перепроверенных цифр.
- {len(sources)} записей ссылок на {documents} уникальных документов и страниц сайтов. Ссылки на разные страницы одного PDF не считаются разными документами.
- {index_cards} базовых карточек каталожного перечня: полная техническая спецификация по ним ещё не извлечена.
- {len(data['operations'])} рабочих режимов, из них {len(fuel_ops)} с числовыми значениями расхода. Одна точка испытания не считается диапазоном нормы.
- {len(data['relationships'])} подтверждённых связей агрегатов.

Это первый структурированный массив. Он не является исчерпывающим реестром РФ. Фактические пробелы и региональные исполнения видны в интерфейсе. Количество карточек включает варианты одной модели.

## Файлы

- `catalog.html`: самостоятельный поиск, фильтры, карточки, операции, ссылки и сценарный калькулятор.
- `catalog.sqlite`: нормализованная основная база. Открывается любым клиентом SQLite, например через Python sqlite3.
- `catalog.json`: переносимый полный снимок с источниками на уровне полей.
- `catalog.csv`: плоская выгрузка базовых характеристик, UTF-8 с BOM, разделитель `;`. Полные режимы, связи и происхождение каждого поля — в JSON и SQLite.
- `fuel_operations.csv`: таблица рабочих режимов, л/ч, пометок точности, временной базы, формул и источников. Нормативы и расчёты отделены от замеров.
- `schema.sql`: структура таблиц и представление v_catalog.
- `data_parts/`: исходные структурированные части сбора для последующего объединения.
- `scripts/build_catalog.py`: воспроизводимая сборка на стандартном Python 3.
- `scripts/catalog.template.html`: шаблон просмотрщика.
- `crawl_manifest.json`: прочитанные и обнаруженные адреса для продолжения сбора. Статус extracted означает извлечение выбранных данных, а не обход всего домена.
- `AUDIT_RU.md`: границы доверия, заполненность запросных полей и критерий полноты.
- `audit_report.json`, `field_coverage.csv`, `source_register.csv`, `entity_audit.csv`: результаты повторяемой проверки и подробные реестры, если включены в пакет.

## Структура данных

entities описывает машину, двигатель, коробку передач или оборудование. specifications хранит отдельные характеристики с исходным значением и единицей. specification_sources связывает каждую характеристику с документом. relationships описывает только подтверждённую установку или совместимость. operating_modes хранит операцию, рабочую точку, мощность, частоты вращения, расход, временную базу и метод получения. Разные редакции и комплектации остаются разными записями.

Числовые пропуски представлены NULL. Мощность ДВС, мощность ВОМ, мощность потока жидкости, входная мощность насоса и рекомендуемая мощность тягача — разные поля. Номинальная и максимальная мощность, gross/net и hp/метрическая л.с. не объединены. Если л.с. рассчитываются из кВт, применяется 1 л.с. = 0,73549875 кВт и результат обозначается как пересчёт.

## Расход и мощность

1. Для гидравлики: Pжидк[кВт] = Δp[бар] × Q[л/мин] / 600. Нужны одновременно измеренные давление и подача, а не два независимых паспортных максимума.
2. Мощность на входе насоса: Pвал = Pжидк / ηнасоса. Если паспорт уже даёт входную мощность, повторно учитывать КПД насоса нельзя.
3. Приведение к двигателю: Pдвс = Pагрегат / ηпривода + Pдвижение + Pпрочее. Одну энергетическую ветвь учитывают один раз; одновременность работы агрегатов должна быть подтверждена.
4. q[л/ч] = Pдвс[кВт] × b[г/(кВт·ч)] / (1000 × ρ[кг/л]). Удельный расход должен соответствовать конкретным оборотам и нагрузке. Минимальный паспортный b не является универсальным.
5. При нулевой внешней мощности у работающего двигателя сохраняется расход. Калькулятор не выдаёт ноль для такого режима. Нужен замер без нагрузки на заданных оборотах.
6. Средний сменный расход: сумма qᵢtᵢ / сумма tᵢ. Не смешивать час работы агрегата, час смены и моточас счётчика.

В версии 2 добавлены архивные нормативы и приблизительные режимы: normative — ориентировочный норматив, calculated — расчёт из опубликованных величин, estimated — модельная оценка с низкой уверенностью. Для каждого такого значения сохраняется явная пометка точности. Оператор ≤ обозначает верхний предел; ≈ — ориентировочное значение. Эти показатели не считаются измеренными диапазонами расхода.

Калькулятор в HTML — самостоятельная иллюстрация с редактируемыми допущениями. Его результаты не записаны в карточки как заводские данные и не используются как подтверждённые нормы. Низкие нагрузки, прогрев, регенерация, автономные двигатели и привод от отдельного ДВС требуют отдельных режимов.

Источники методики: Parker MSG30-5521-M1/UK, стр. 2, https://www.parker.com/content/dam/Parker-com/Literature/PMDE/Service_Manuals/Truck_Hydraulics/MSG30-5521-M1-UK.pdf ; OECD Code 2, https://www.oecd.org/content/dam/oecd/en/topics/policy-sub-issues/tractors/02-Code2-EN.pdf .

## Развитие

SQLite удобен для локального хранения и обмена одним файлом. Для запуска HTML без сервера используется встроенный JSON. При появлении многопользовательского сервера данные можно перенести в PostgreSQL, сохранив идентификаторы, источники и отношения; SQL-синтаксис схемы потребует обычной миграции, а не копирования без изменений.

Для большого дальнейшего сбора: обнаружение документов по производителям, очередь URL, извлечение таблиц, нормализация единиц, идентификация комплектации, проверка конфликтов, отдельная очередь ручной проверки, новая версия базы. Не подтверждать совместимость по одному совпадению имени двигателя. Полные защищённые руководства не переиздаются; хранятся факты и ссылки.

Обновить HTML: загрузите новый `catalog.json` кнопкой «Импорт JSON»; изменение действует до закрытия страницы. Для постоянного нового HTML пересоберите пакет: `python scripts/build_catalog.py --parts data_parts --output .`. Веб-паук и автоматическое обновление по расписанию в этом пакете не запускаются: реестр адресов подготовлен для следующего этапа.

## Проверка

Сборщик проверяет идентификаторы, ссылки на источники, внешние ключи, целостность SQLite и порядок границ расхода. Числа не дополняются автоматически по похожим моделям. Отдельный отчёт проверки интерфейса находится в `validation.json`, если включён в пакет.

Наличие источника не означает независимую повторную проверку каждой цифры. Фиксированный знаменатель всего рынка РФ пока не задан, поэтому процент рыночной полноты неизвестен. Для повторяемой структурной проверки используйте `python scripts/verify_catalog.py --directory .`, если скрипт включён в поставку. Проверка не скачивает источники и не доказывает правильность опубликованных изготовителем сведений.
'''
(OUT/'README_RU.md').write_text(readme,encoding='utf-8')
(OUT/'crawl_manifest.json').write_text(json.dumps(data['crawl_targets'],ensure_ascii=False,indent=2),encoding='utf-8')
(OUT/'coverage.json').write_text(json.dumps(data['meta'],ensure_ascii=False,indent=2),encoding='utf-8')
shutil.copy2(HERE/'schema.sql',OUT/'schema.sql') if (HERE/'schema.sql').resolve()!=(OUT/'schema.sql').resolve() else None
scripts=OUT/'scripts';scripts.mkdir(exist_ok=True)
for name in ['build_catalog.py','schema.sql','catalog.template.html','verify_catalog.py','test_catalog_vm.mjs']:
    if (HERE/name).resolve()!=(scripts/name).resolve():shutil.copy2(HERE/name,scripts/name)
parts=OUT/'data_parts';parts.mkdir(exist_ok=True)
for p in part_paths:
    if p.resolve()!=(parts/p.name).resolve():shutil.copy2(p,parts/p.name)
print(json.dumps(data['meta']['counts'],ensure_ascii=False))
print('SQLite integrity and all foreign keys: OK')
