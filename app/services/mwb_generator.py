"""
MySQL Workbench ERD Generator

dev_summary.md의 데이터 모델을 파싱하여 .mwb 파일을 생성합니다.
기존 mwb 템플릿을 기반으로 테이블을 추가합니다.
"""

import xml.etree.ElementTree as ET
import uuid
import zipfile
import os
import re
import tempfile
import shutil
from dataclasses import dataclass, field
from typing import List, Tuple
from pathlib import Path


@dataclass
class Column:
    name: str
    data_type: str
    length: int = -1
    precision: int = -1
    scale: int = -1
    is_not_null: bool = False
    is_primary_key: bool = False
    is_auto_increment: bool = False
    default_value: str = ""
    comment: str = ""


@dataclass
class Table:
    name: str
    columns: List[Column] = field(default_factory=list)
    primary_key_columns: List[str] = field(default_factory=list)
    engine: str = "InnoDB"
    comment: str = ""


@dataclass
class Relationship:
    """ERD 관계 정의"""
    from_table: str  # 참조하는 테이블 (FK가 있는 테이블)
    to_table: str    # 참조되는 테이블 (PK가 있는 테이블)
    fk_column: str   # FK 컬럼명
    is_one_to_one: bool = False  # True면 1:1, False면 1:N


# MySQL datatype mapping to Workbench internal types
DATATYPE_MAP = {
    'bigint': 'com.mysql.rdbms.mysql.datatype.bigint',
    'int': 'com.mysql.rdbms.mysql.datatype.int',
    'integer': 'com.mysql.rdbms.mysql.datatype.int',
    'mediumint': 'com.mysql.rdbms.mysql.datatype.mediumint',
    'smallint': 'com.mysql.rdbms.mysql.datatype.smallint',
    'tinyint': 'com.mysql.rdbms.mysql.datatype.tinyint',
    'decimal': 'com.mysql.rdbms.mysql.datatype.decimal',
    'numeric': 'com.mysql.rdbms.mysql.datatype.decimal',
    'float': 'com.mysql.rdbms.mysql.datatype.float',
    'double': 'com.mysql.rdbms.mysql.datatype.double',
    'bit': 'com.mysql.rdbms.mysql.datatype.bit',
    'char': 'com.mysql.rdbms.mysql.datatype.char',
    'varchar': 'com.mysql.rdbms.mysql.datatype.varchar',
    'binary': 'com.mysql.rdbms.mysql.datatype.binary',
    'varbinary': 'com.mysql.rdbms.mysql.datatype.varbinary',
    'tinyblob': 'com.mysql.rdbms.mysql.datatype.tinyblob',
    'blob': 'com.mysql.rdbms.mysql.datatype.blob',
    'mediumblob': 'com.mysql.rdbms.mysql.datatype.mediumblob',
    'longblob': 'com.mysql.rdbms.mysql.datatype.longblob',
    'tinytext': 'com.mysql.rdbms.mysql.datatype.tinytext',
    'text': 'com.mysql.rdbms.mysql.datatype.text',
    'mediumtext': 'com.mysql.rdbms.mysql.datatype.mediumtext',
    'longtext': 'com.mysql.rdbms.mysql.datatype.longtext',
    'enum': 'com.mysql.rdbms.mysql.datatype.enum',
    'set': 'com.mysql.rdbms.mysql.datatype.set',
    'date': 'com.mysql.rdbms.mysql.datatype.date',
    'time': 'com.mysql.rdbms.mysql.datatype.time',
    'datetime': 'com.mysql.rdbms.mysql.datatype.datetime_f',
    'timestamp': 'com.mysql.rdbms.mysql.datatype.timestamp_f',
    'year': 'com.mysql.rdbms.mysql.datatype.year',
    'json': 'com.mysql.rdbms.mysql.datatype.json',
    'boolean': 'com.mysql.rdbms.mysql.datatype.tinyint',
    'bool': 'com.mysql.rdbms.mysql.datatype.tinyint',
}

# 템플릿 파일 경로
TEMPLATE_PATH = Path(__file__).parent.parent / "templates" / "empty_template.mwb"


def generate_uuid() -> str:
    """Generate a UUID in the format used by MySQL Workbench."""
    return "{" + str(uuid.uuid4()).upper() + "}"


def parse_dev_summary_tables(content: str) -> List[Table]:
    """Parse dev_summary.md content and extract table definitions."""
    tables = []

    # 데이터 모델 섹션 추출
    model_match = re.search(r'## \d+\. 데이터 모델\s*\n(.*?)(?=## \d+\. ERD|## \d+\. API|\Z)', content, re.DOTALL)
    if not model_match:
        return tables

    model_section = model_match.group(1)

    # 테이블 파싱: #### `table_name(설명)`
    table_pattern = r'#### `(\w+)\(([^)]+)\)`\s*\n\s*\|[^\n]+\n\|[-|\s]+\n((?:\|[^\n]+\n)*)'
    table_matches = re.findall(table_pattern, model_section)

    for table_name, table_desc, columns_section in table_matches:
        table = Table(name=table_name, comment=table_desc)

        for row in columns_section.strip().split('\n'):
            if not row.strip():
                continue

            cols = [c.strip() for c in row.split('|')]
            cols = [c for c in cols if c]

            if len(cols) >= 4:
                col_name = cols[0]
                col_type_raw = cols[1].upper()
                constraints = cols[2].upper()
                description = cols[3]

                # 타입과 길이 파싱
                type_match = re.match(r'(\w+)(?:\((\d+)(?:,(\d+))?\))?', col_type_raw)
                if type_match:
                    data_type = type_match.group(1).lower()
                    length = int(type_match.group(2)) if type_match.group(2) else -1
                    scale = int(type_match.group(3)) if type_match.group(3) else -1
                else:
                    data_type = col_type_raw.lower()
                    length = -1
                    scale = -1

                # VARCHAR 기본 길이 설정
                if data_type == 'varchar' and length == -1:
                    len_match = re.search(r'\((\d+)\)', cols[1])
                    if len_match:
                        length = int(len_match.group(1))
                    else:
                        length = 255

                column = Column(
                    name=col_name,
                    data_type=data_type,
                    length=length,
                    scale=scale,
                    is_not_null='NOT NULL' in constraints or 'PK' in constraints,
                    is_primary_key='PK' in constraints,
                    is_auto_increment='AUTO_INCREMENT' in constraints,
                    comment=description
                )

                # DEFAULT 값 파싱
                default_match = re.search(r'DEFAULT\s+(\S+)', constraints)
                if default_match:
                    column.default_value = default_match.group(1)

                table.columns.append(column)

                if column.is_primary_key:
                    table.primary_key_columns.append(col_name)

        tables.append(table)

    return tables


def parse_erd_relationships(content: str) -> List[Relationship]:
    """Parse ERD section to extract table relationships."""
    relationships = []

    # ERD 섹션 추출 (헤더에 추가 텍스트가 있을 수 있음)
    erd_match = re.search(r'## \d+\. ERD[^\n]*\n+```mermaid\s*\nerDiagram\s*(.*?)```', content, re.DOTALL)
    if not erd_match:
        return relationships

    erd_section = erd_match.group(1)

    # 관계 파싱: table1 ||--o{ table2 : "column_name" 또는 table1 ||--o| table2 : "column_name"
    # ||--o{ = one to many, ||--o| = one to one
    rel_pattern = r'(\w+)\s+\|\|--o([{|])\s+(\w+)\s*:\s*"(\w+)"'

    for match in re.finditer(rel_pattern, erd_section):
        to_table = match.group(1)      # 참조되는 테이블 (1 side)
        rel_type = match.group(2)      # { = many, | = one
        from_table = match.group(3)    # FK가 있는 테이블 (many side)
        fk_column = match.group(4)     # FK 컬럼명

        relationships.append(Relationship(
            from_table=from_table,
            to_table=to_table,
            fk_column=fk_column,
            is_one_to_one=(rel_type == '|')
        ))

    return relationships


def add_table_to_schema(schema_tables_elem, table: Table, schema_id: str) -> Tuple[str, dict]:
    """Add a table to the schema and return the table ID and column IDs."""
    table_id = generate_uuid()
    column_ids = {}

    new_table = ET.SubElement(schema_tables_elem, 'value')
    new_table.set('type', 'object')
    new_table.set('struct-name', 'db.mysql.Table')
    new_table.set('id', table_id)
    new_table.set('struct-checksum', '0x4564421a')

    # Table properties
    ET.SubElement(new_table, 'value', type='string', key='avgRowLength').text = ''
    ET.SubElement(new_table, 'value', type='int', key='checksum').text = '0'

    # Columns list
    columns_elem = ET.SubElement(new_table, 'value')
    columns_elem.set('type', 'list')
    columns_elem.set('content-type', 'object')
    columns_elem.set('content-struct-name', 'db.mysql.Column')
    columns_elem.set('key', 'columns')

    # Add columns
    for col in table.columns:
        col_id = generate_uuid()
        column_ids[col.name] = col_id

        col_elem = ET.SubElement(columns_elem, 'value')
        col_elem.set('type', 'object')
        col_elem.set('struct-name', 'db.mysql.Column')
        col_elem.set('id', col_id)
        col_elem.set('struct-checksum', '0xba88e21c')

        ET.SubElement(col_elem, 'value', type='int', key='autoIncrement').text = '1' if col.is_auto_increment else '0'
        ET.SubElement(col_elem, 'value', type='string', key='expression').text = ''
        ET.SubElement(col_elem, 'value', type='int', key='generated').text = '0'
        ET.SubElement(col_elem, 'value', type='string', key='generatedStorage').text = ''
        ET.SubElement(col_elem, 'value', type='string', key='characterSetName').text = ''

        checks = ET.SubElement(col_elem, 'value')
        checks.set('type', 'list')
        checks.set('content-type', 'object')
        checks.set('content-struct-name', 'db.CheckConstraint')
        checks.set('key', 'checks')

        ET.SubElement(col_elem, 'value', type='string', key='collationName').text = ''
        ET.SubElement(col_elem, 'value', type='string', key='datatypeExplicitParams').text = ''
        ET.SubElement(col_elem, 'value', type='string', key='defaultValue').text = col.default_value
        ET.SubElement(col_elem, 'value', type='int', key='defaultValueIsNull').text = '0'

        flags = ET.SubElement(col_elem, 'value')
        flags.set('type', 'list')
        flags.set('content-type', 'string')
        flags.set('key', 'flags')

        ET.SubElement(col_elem, 'value', type='int', key='isNotNull').text = '1' if col.is_not_null else '0'
        ET.SubElement(col_elem, 'value', type='int', key='length').text = str(col.length)
        ET.SubElement(col_elem, 'value', type='int', key='precision').text = str(col.precision)
        ET.SubElement(col_elem, 'value', type='int', key='scale').text = str(col.scale)

        simple_type = ET.SubElement(col_elem, 'link')
        simple_type.set('type', 'object')
        simple_type.set('struct-name', 'db.SimpleDatatype')
        simple_type.set('key', 'simpleType')
        simple_type.text = DATATYPE_MAP.get(col.data_type, 'com.mysql.rdbms.mysql.datatype.varchar')

        ET.SubElement(col_elem, 'value', type='string', key='comment').text = col.comment
        ET.SubElement(col_elem, 'value', type='string', key='name').text = col.name
        ET.SubElement(col_elem, 'value', type='string', key='oldName').text = ''

        owner = ET.SubElement(col_elem, 'link')
        owner.set('type', 'object')
        owner.set('struct-name', 'GrtObject')
        owner.set('key', 'owner')
        owner.text = table_id

    # More table properties
    ET.SubElement(new_table, 'value', type='string', key='connectionString').text = ''
    ET.SubElement(new_table, 'value', type='string', key='defaultCharacterSetName').text = ''
    ET.SubElement(new_table, 'value', type='string', key='defaultCollationName').text = ''
    ET.SubElement(new_table, 'value', type='int', key='delayKeyWrite').text = '0'

    # Foreign keys (empty)
    fk = ET.SubElement(new_table, 'value')
    fk.set('type', 'list')
    fk.set('content-type', 'object')
    fk.set('content-struct-name', 'db.mysql.ForeignKey')
    fk.set('key', 'foreignKeys')

    # Indices list
    indices = ET.SubElement(new_table, 'value')
    indices.set('type', 'list')
    indices.set('content-type', 'object')
    indices.set('content-struct-name', 'db.mysql.Index')
    indices.set('key', 'indices')

    # Add PRIMARY KEY index if there are primary key columns
    pk_index_id = None
    if table.primary_key_columns:
        pk_index_id = generate_uuid()
        pk_index = ET.SubElement(indices, 'value')
        pk_index.set('type', 'object')
        pk_index.set('struct-name', 'db.mysql.Index')
        pk_index.set('id', pk_index_id)
        pk_index.set('struct-checksum', '0xdb1989cd')

        ET.SubElement(pk_index, 'value', type='string', key='algorithm').text = ''

        pk_columns = ET.SubElement(pk_index, 'value')
        pk_columns.set('type', 'list')
        pk_columns.set('content-type', 'object')
        pk_columns.set('content-struct-name', 'db.mysql.IndexColumn')
        pk_columns.set('key', 'columns')

        for pk_col_name in table.primary_key_columns:
            if pk_col_name in column_ids:
                pk_idx_col_id = generate_uuid()
                pk_idx_col = ET.SubElement(pk_columns, 'value')
                pk_idx_col.set('type', 'object')
                pk_idx_col.set('struct-name', 'db.mysql.IndexColumn')
                pk_idx_col.set('id', pk_idx_col_id)
                pk_idx_col.set('struct-checksum', '0x62630b3c')

                ET.SubElement(pk_idx_col, 'value', type='int', key='columnLength').text = '0'
                ET.SubElement(pk_idx_col, 'value', type='string', key='comment').text = ''
                ET.SubElement(pk_idx_col, 'value', type='int', key='descend').text = '0'
                ET.SubElement(pk_idx_col, 'value', type='string', key='expression').text = ''

                ref_col = ET.SubElement(pk_idx_col, 'link')
                ref_col.set('type', 'object')
                ref_col.set('struct-name', 'db.Column')
                ref_col.set('key', 'referencedColumn')
                ref_col.text = column_ids[pk_col_name]

                ET.SubElement(pk_idx_col, 'value', type='string', key='name').text = ''

                pk_idx_owner = ET.SubElement(pk_idx_col, 'link')
                pk_idx_owner.set('type', 'object')
                pk_idx_owner.set('struct-name', 'GrtObject')
                pk_idx_owner.set('key', 'owner')
                pk_idx_owner.text = pk_index_id

        ET.SubElement(pk_index, 'value', type='string', key='indexKind').text = ''
        ET.SubElement(pk_index, 'value', type='int', key='keyBlockSize').text = '0'
        ET.SubElement(pk_index, 'value', type='string', key='lockOption').text = ''
        ET.SubElement(pk_index, 'value', type='int', key='visible').text = '1'
        ET.SubElement(pk_index, 'value', type='string', key='withParser').text = ''
        ET.SubElement(pk_index, 'value', type='string', key='comment').text = ''
        ET.SubElement(pk_index, 'value', type='int', key='deferability').text = '0'
        # PK 인덱스 이름: idx_{pk_column}_01
        pk_index_name = f"idx_{table.primary_key_columns[0]}_01"

        ET.SubElement(pk_index, 'value', type='string', key='indexType').text = 'PRIMARY'
        ET.SubElement(pk_index, 'value', type='int', key='isPrimary').text = '1'
        ET.SubElement(pk_index, 'value', type='string', key='name').text = pk_index_name
        ET.SubElement(pk_index, 'value', type='int', key='unique').text = '0'
        ET.SubElement(pk_index, 'value', type='int', key='commentedOut').text = '0'
        ET.SubElement(pk_index, 'value', type='string', key='createDate').text = ''

        pk_custom = ET.SubElement(pk_index, 'value')
        pk_custom.set('type', 'dict')
        pk_custom.set('key', 'customData')

        ET.SubElement(pk_index, 'value', type='string', key='lastChangeDate').text = ''
        ET.SubElement(pk_index, 'value', type='int', key='modelOnly').text = '0'

        pk_named_owner = ET.SubElement(pk_index, 'link')
        pk_named_owner.set('type', 'object')
        pk_named_owner.set('struct-name', 'GrtNamedObject')
        pk_named_owner.set('key', 'owner')
        pk_named_owner.text = table_id

        ET.SubElement(pk_index, 'value', type='string', key='temp_sql').text = ''
        ET.SubElement(pk_index, 'value', type='string', key='oldName').text = pk_index_name

    # More table properties
    ET.SubElement(new_table, 'value', type='string', key='keyBlockSize').text = ''
    ET.SubElement(new_table, 'value', type='string', key='maxRows').text = ''
    ET.SubElement(new_table, 'value', type='string', key='mergeInsert').text = ''
    ET.SubElement(new_table, 'value', type='string', key='mergeUnion').text = ''
    ET.SubElement(new_table, 'value', type='string', key='minRows').text = ''
    ET.SubElement(new_table, 'value', type='string', key='nextAutoInc').text = ''
    ET.SubElement(new_table, 'value', type='string', key='packKeys').text = ''
    ET.SubElement(new_table, 'value', type='int', key='partitionCount').text = '0'

    partitions = ET.SubElement(new_table, 'value')
    partitions.set('type', 'list')
    partitions.set('content-type', 'object')
    partitions.set('content-struct-name', 'db.mysql.PartitionDefinition')
    partitions.set('key', 'partitionDefinitions')

    ET.SubElement(new_table, 'value', type='string', key='partitionExpression').text = ''
    ET.SubElement(new_table, 'value', type='int', key='partitionKeyAlgorithm').text = '0'
    ET.SubElement(new_table, 'value', type='string', key='partitionType').text = ''
    ET.SubElement(new_table, 'value', type='string', key='password').text = ''

    if pk_index_id:
        primary_key_link = ET.SubElement(new_table, 'link')
        primary_key_link.set('type', 'object')
        primary_key_link.set('struct-name', 'db.mysql.Index')
        primary_key_link.set('key', 'primaryKey')
        primary_key_link.text = pk_index_id

    ET.SubElement(new_table, 'value', type='string', key='raidChunkSize').text = ''
    ET.SubElement(new_table, 'value', type='string', key='raidChunks').text = ''
    ET.SubElement(new_table, 'value', type='string', key='raidType').text = ''
    ET.SubElement(new_table, 'value', type='string', key='rowFormat').text = ''
    ET.SubElement(new_table, 'value', type='string', key='statsAutoRecalc').text = ''
    ET.SubElement(new_table, 'value', type='string', key='statsPersistent').text = ''
    ET.SubElement(new_table, 'value', type='int', key='statsSamplePages').text = '0'
    ET.SubElement(new_table, 'value', type='int', key='subpartitionCount').text = '0'
    ET.SubElement(new_table, 'value', type='string', key='subpartitionExpression').text = ''
    ET.SubElement(new_table, 'value', type='int', key='subpartitionKeyAlgorithm').text = '0'
    ET.SubElement(new_table, 'value', type='string', key='subpartitionType').text = ''
    ET.SubElement(new_table, 'value', type='string', key='tableDataDir').text = ''
    ET.SubElement(new_table, 'value', type='string', key='tableEngine').text = table.engine
    ET.SubElement(new_table, 'value', type='string', key='tableIndexDir').text = ''
    ET.SubElement(new_table, 'value', type='string', key='tableSpace').text = ''

    triggers = ET.SubElement(new_table, 'value')
    triggers.set('type', 'list')
    triggers.set('content-type', 'object')
    triggers.set('content-struct-name', 'db.mysql.Trigger')
    triggers.set('key', 'triggers')

    ET.SubElement(new_table, 'value', type='int', key='isStub').text = '0'
    ET.SubElement(new_table, 'value', type='int', key='isSystem').text = '0'
    ET.SubElement(new_table, 'value', type='int', key='isTemporary').text = '0'
    ET.SubElement(new_table, 'value', type='string', key='temporaryScope').text = ''
    ET.SubElement(new_table, 'value', type='int', key='commentedOut').text = '0'
    ET.SubElement(new_table, 'value', type='string', key='createDate').text = ''

    custom_data = ET.SubElement(new_table, 'value')
    custom_data.set('type', 'dict')
    custom_data.set('key', 'customData')

    ET.SubElement(new_table, 'value', type='string', key='lastChangeDate').text = ''
    ET.SubElement(new_table, 'value', type='int', key='modelOnly').text = '0'
    ET.SubElement(new_table, 'value', type='string', key='name').text = table.name

    table_owner = ET.SubElement(new_table, 'link')
    table_owner.set('type', 'object')
    table_owner.set('struct-name', 'GrtNamedObject')
    table_owner.set('key', 'owner')
    table_owner.text = schema_id

    ET.SubElement(new_table, 'value', type='string', key='temp_sql').text = ''
    ET.SubElement(new_table, 'value', type='string', key='comment').text = table.comment
    ET.SubElement(new_table, 'value', type='string', key='oldName').text = ''

    return table_id, column_ids


def add_table_figure(figures_elem, table: Table, table_id: str, diagram_id: str, layer_id: str, position: Tuple[float, float]) -> str:
    """Add a table figure to the diagram."""
    figure_id = generate_uuid()

    new_figure = ET.SubElement(figures_elem, 'value')
    new_figure.set('type', 'object')
    new_figure.set('struct-name', 'workbench.physical.TableFigure')
    new_figure.set('id', figure_id)
    new_figure.set('struct-checksum', '0x3b14eccb')

    ET.SubElement(new_figure, 'value', type='int', key='columnsExpanded').text = '1'
    ET.SubElement(new_figure, 'value', type='int', key='foreignKeysExpanded').text = '0'
    ET.SubElement(new_figure, 'value', type='int', key='indicesExpanded').text = '1'
    ET.SubElement(new_figure, 'value', type='int', key='summarizeDisplay').text = '-1'

    table_link = ET.SubElement(new_figure, 'link')
    table_link.set('type', 'object')
    table_link.set('struct-name', 'db.Table')
    table_link.set('key', 'table')
    table_link.text = table_id

    ET.SubElement(new_figure, 'value', type='int', key='triggersExpanded').text = '0'
    ET.SubElement(new_figure, 'value', type='string', key='color').text = '#98BFDA'
    ET.SubElement(new_figure, 'value', type='int', key='expanded').text = '1'

    # Calculate height based on number of columns
    height = 40 + len(table.columns) * 20
    ET.SubElement(new_figure, 'value', type='real', key='height').text = str(height)

    layer_link = ET.SubElement(new_figure, 'link')
    layer_link.set('type', 'object')
    layer_link.set('struct-name', 'model.Layer')
    layer_link.set('key', 'layer')
    layer_link.text = layer_id

    ET.SubElement(new_figure, 'value', type='real', key='left').text = str(position[0])
    ET.SubElement(new_figure, 'value', type='int', key='locked').text = '0'
    ET.SubElement(new_figure, 'value', type='int', key='manualSizing').text = '0'
    ET.SubElement(new_figure, 'value', type='real', key='top').text = str(position[1])
    ET.SubElement(new_figure, 'value', type='real', key='width').text = '200'

    owner_link = ET.SubElement(new_figure, 'link')
    owner_link.set('type', 'object')
    owner_link.set('struct-name', 'model.Diagram')
    owner_link.set('key', 'owner')
    owner_link.text = diagram_id

    ET.SubElement(new_figure, 'value', type='int', key='visible').text = '1'
    ET.SubElement(new_figure, 'value', type='string', key='name').text = table.name

    return figure_id


def add_foreign_key(
    table_elem,
    rel: Relationship,
    table_id: str,
    ref_table_id: str,
    fk_column_id: str,
    ref_pk_column_id: str
) -> str:
    """Add a foreign key to a table element."""
    fk_id = generate_uuid()

    # Find foreignKeys element
    fk_list = table_elem.find("./value[@key='foreignKeys']")
    if fk_list is None:
        return None

    fk_elem = ET.SubElement(fk_list, 'value')
    fk_elem.set('type', 'object')
    fk_elem.set('struct-name', 'db.mysql.ForeignKey')
    fk_elem.set('id', fk_id)
    fk_elem.set('struct-checksum', '0x1d1b91bf')

    # Referenced table
    ref_table_link = ET.SubElement(fk_elem, 'link')
    ref_table_link.set('type', 'object')
    ref_table_link.set('struct-name', 'db.Table')
    ref_table_link.set('key', 'referencedTable')
    ref_table_link.text = ref_table_id

    # Columns (FK column)
    columns = ET.SubElement(fk_elem, 'value')
    columns.set('type', 'list')
    columns.set('content-type', 'object')
    columns.set('content-struct-name', 'db.Column')
    columns.set('key', 'columns')

    col_link = ET.SubElement(columns, 'link')
    col_link.set('type', 'object')
    col_link.set('struct-name', 'db.Column')
    col_link.text = fk_column_id

    # Custom data
    custom_data = ET.SubElement(fk_elem, 'value')
    custom_data.set('type', 'dict')
    custom_data.set('key', 'customData')

    ET.SubElement(fk_elem, 'value', type='int', key='deferability').text = '0'
    ET.SubElement(fk_elem, 'value', type='string', key='deleteRule').text = 'NO ACTION'

    ET.SubElement(fk_elem, 'value', type='int', key='mandatory').text = '1'
    ET.SubElement(fk_elem, 'value', type='int', key='many').text = '0' if rel.is_one_to_one else '1'
    ET.SubElement(fk_elem, 'value', type='int', key='modelOnly').text = '0'

    # Owner
    owner_link = ET.SubElement(fk_elem, 'link')
    owner_link.set('type', 'object')
    owner_link.set('struct-name', 'GrtNamedObject')
    owner_link.set('key', 'owner')
    owner_link.text = table_id

    # Referenced columns (PK column)
    ref_columns = ET.SubElement(fk_elem, 'value')
    ref_columns.set('type', 'list')
    ref_columns.set('content-type', 'object')
    ref_columns.set('content-struct-name', 'db.Column')
    ref_columns.set('key', 'referencedColumns')

    ref_col_link = ET.SubElement(ref_columns, 'link')
    ref_col_link.set('type', 'object')
    ref_col_link.set('struct-name', 'db.Column')
    ref_col_link.text = ref_pk_column_id

    ET.SubElement(fk_elem, 'value', type='int', key='referencedMandatory').text = '1'
    ET.SubElement(fk_elem, 'value', type='string', key='updateRule').text = 'NO ACTION'
    ET.SubElement(fk_elem, 'value', type='string', key='comment').text = ''

    fk_name = f"fk_{rel.from_table}_{rel.fk_column}"
    ET.SubElement(fk_elem, 'value', type='string', key='name').text = fk_name
    ET.SubElement(fk_elem, 'value', type='string', key='oldName').text = fk_name

    return fk_id


def add_connection(
    connections_elem,
    rel: Relationship,
    fk_id: str,
    start_figure_id: str,
    end_figure_id: str,
    diagram_id: str
) -> str:
    """Add a connection (relationship line) to the diagram."""
    conn_id = generate_uuid()

    conn_elem = ET.SubElement(connections_elem, 'value')
    conn_elem.set('type', 'object')
    conn_elem.set('struct-name', 'workbench.physical.Connection')
    conn_elem.set('id', conn_id)
    conn_elem.set('struct-checksum', '0x20d66bc5')

    fk_name = f"fk_{rel.from_table}_{rel.fk_column}"
    ET.SubElement(conn_elem, 'value', type='string', key='caption').text = fk_name
    ET.SubElement(conn_elem, 'value', type='real', key='captionXOffs').text = '0'
    ET.SubElement(conn_elem, 'value', type='real', key='captionYOffs').text = '0'
    ET.SubElement(conn_elem, 'value', type='string', key='comment').text = ''
    ET.SubElement(conn_elem, 'value', type='real', key='endCaptionXOffs').text = '0'
    ET.SubElement(conn_elem, 'value', type='real', key='endCaptionYOffs').text = '0'
    ET.SubElement(conn_elem, 'value', type='string', key='extraCaption').text = ''
    ET.SubElement(conn_elem, 'value', type='real', key='extraCaptionXOffs').text = '0'
    ET.SubElement(conn_elem, 'value', type='real', key='extraCaptionYOffs').text = '0'

    # Foreign key link
    fk_link = ET.SubElement(conn_elem, 'link')
    fk_link.set('type', 'object')
    fk_link.set('struct-name', 'db.ForeignKey')
    fk_link.set('key', 'foreignKey')
    fk_link.text = fk_id

    ET.SubElement(conn_elem, 'value', type='real', key='middleSegmentOffset').text = '0'
    ET.SubElement(conn_elem, 'value', type='real', key='startCaptionXOffs').text = '0'
    ET.SubElement(conn_elem, 'value', type='real', key='startCaptionYOffs').text = '0'
    ET.SubElement(conn_elem, 'value', type='int', key='drawSplit').text = '0'

    # End figure (referenced table)
    end_fig_link = ET.SubElement(conn_elem, 'link')
    end_fig_link.set('type', 'object')
    end_fig_link.set('struct-name', 'model.Figure')
    end_fig_link.set('key', 'endFigure')
    end_fig_link.text = end_figure_id

    # Start figure (FK table)
    start_fig_link = ET.SubElement(conn_elem, 'link')
    start_fig_link.set('type', 'object')
    start_fig_link.set('struct-name', 'model.Figure')
    start_fig_link.set('key', 'startFigure')
    start_fig_link.text = start_figure_id

    # Owner (diagram)
    owner_link = ET.SubElement(conn_elem, 'link')
    owner_link.set('type', 'object')
    owner_link.set('struct-name', 'model.Diagram')
    owner_link.set('key', 'owner')
    owner_link.text = diagram_id

    ET.SubElement(conn_elem, 'value', type='int', key='visible').text = '1'
    ET.SubElement(conn_elem, 'value', type='string', key='name').text = ''

    return conn_id


def generate_mwb_file(dev_summary_content: str, output_path: Path, project_name: str) -> bool:
    """Generate a .mwb file from dev_summary.md content using template."""
    # Parse tables from dev_summary
    tables = parse_dev_summary_tables(dev_summary_content)

    if not tables:
        return False

    # Parse relationships from ERD
    relationships = parse_erd_relationships(dev_summary_content)

    # Check template exists
    if not TEMPLATE_PATH.exists():
        raise FileNotFoundError(f"Template not found: {TEMPLATE_PATH}")

    # Create temp directory
    temp_dir = tempfile.mkdtemp()

    try:
        # Extract template
        with zipfile.ZipFile(TEMPLATE_PATH, 'r') as zipf:
            zipf.extractall(temp_dir)

        xml_path = os.path.join(temp_dir, 'document.mwb.xml')

        # Parse XML
        tree = ET.parse(xml_path)
        root = tree.getroot()

        # Find schema and diagram elements
        schema_id = None
        schema_tables = None
        diagram_id = None
        layer_id = None
        figures_elem = None
        connections_elem = None

        for physical_model in root.findall(".//value[@struct-name='workbench.physical.Model']"):
            catalog = physical_model.find("./value[@struct-name='db.mysql.Catalog'][@key='catalog']")
            if catalog is not None:
                schemata = catalog.find("./value[@key='schemata']")
                if schemata is not None:
                    schema = schemata.find("./value[@struct-name='db.mysql.Schema']")
                    if schema is not None:
                        schema_id = schema.get('id')
                        schema_tables = schema.find("./value[@key='tables']")

            diagrams = physical_model.find("./value[@key='diagrams']")
            if diagrams is not None:
                diagram = diagrams.find("./value[@struct-name='workbench.physical.Diagram']")
                if diagram is not None:
                    diagram_id = diagram.get('id')
                    figures_elem = diagram.find("./value[@key='figures']")
                    connections_elem = diagram.find("./value[@key='connections']")

                    # Find layer ID (rootLayer is used in MWB)
                    root_layer = diagram.find("./value[@key='rootLayer']")
                    if root_layer is not None:
                        layer_id = root_layer.get('id')

        if schema_tables is None:
            raise ValueError("Could not find tables element in schema")

        if figures_elem is None or layer_id is None:
            raise ValueError("Could not find diagram elements")

        # Track table IDs, column IDs, and figure IDs
        table_ids = {}      # table_name -> table_id
        column_ids = {}     # table_name -> {column_name -> column_id}
        figure_ids = {}     # table_name -> figure_id
        table_elems = {}    # table_name -> table_element

        # Add tables
        start_x = 50
        start_y = 50
        x_offset = 220
        tables_per_row = 4

        for i, table in enumerate(tables):
            # Add to schema
            table_id, col_ids = add_table_to_schema(schema_tables, table, schema_id)
            table_ids[table.name] = table_id
            column_ids[table.name] = col_ids

            # Store table element for FK addition
            table_elem = schema_tables.find(f"./value[@id='{table_id}']")
            table_elems[table.name] = table_elem

            # Add to diagram
            row = i // tables_per_row
            col = i % tables_per_row
            position = (start_x + col * x_offset, start_y + row * 300)
            figure_id = add_table_figure(figures_elem, table, table_id, diagram_id, layer_id, position)
            figure_ids[table.name] = figure_id

        # Add relationships (foreign keys and connections)
        if connections_elem is not None:
            for rel in relationships:
                # Check both tables exist
                if rel.from_table not in table_ids or rel.to_table not in table_ids:
                    continue

                # Check FK column exists
                if rel.fk_column not in column_ids.get(rel.from_table, {}):
                    continue

                # Get referenced table's PK column
                ref_table = next((t for t in tables if t.name == rel.to_table), None)
                if not ref_table or not ref_table.primary_key_columns:
                    continue

                ref_pk_col = ref_table.primary_key_columns[0]
                if ref_pk_col not in column_ids.get(rel.to_table, {}):
                    continue

                # Get IDs
                from_table_id = table_ids[rel.from_table]
                to_table_id = table_ids[rel.to_table]
                fk_column_id = column_ids[rel.from_table][rel.fk_column]
                ref_pk_column_id = column_ids[rel.to_table][ref_pk_col]
                from_figure_id = figure_ids[rel.from_table]
                to_figure_id = figure_ids[rel.to_table]
                table_elem = table_elems[rel.from_table]

                # Add FK (no separate index)
                fk_id = add_foreign_key(
                    table_elem, rel, from_table_id, to_table_id,
                    fk_column_id, ref_pk_column_id
                )

                if fk_id:
                    # Add connection to diagram
                    add_connection(
                        connections_elem, rel, fk_id,
                        from_figure_id, to_figure_id, diagram_id
                    )

        # Save XML
        tree.write(xml_path, encoding='UTF-8', xml_declaration=True)

        # Create output MWB file
        with zipfile.ZipFile(str(output_path), 'w', zipfile.ZIP_DEFLATED) as zipf:
            for root_dir, dirs, files in os.walk(temp_dir):
                for file in files:
                    file_path = os.path.join(root_dir, file)
                    arcname = os.path.relpath(file_path, temp_dir)
                    zipf.write(file_path, arcname)

        return True

    finally:
        shutil.rmtree(temp_dir)


def generate_erd_md_file(content: str, output_path: Path) -> bool:
    """Extract data model and ERD sections from dev_summary.md and write as a standalone ERD markdown file."""
    sections = []

    # 데이터 모델 섹션 추출
    model_match = re.search(
        r'(## \d+\. 데이터 모델\s*\n.*?)(?=## \d+\. ERD|## \d+\. API|\Z)',
        content, re.DOTALL
    )
    if model_match:
        sections.append(model_match.group(1).rstrip())

    # ERD 섹션 추출
    erd_match = re.search(
        r'(## \d+\. ERD[^\n]*\n.*?)(?=## \d+\. API|## \d+\. |\Z)',
        content, re.DOTALL
    )
    if erd_match:
        sections.append(erd_match.group(1).rstrip())

    if not sections:
        return False

    md_content = "\n\n".join(sections) + "\n"
    output_path.write_text(md_content, encoding="utf-8")
    return True


def korean_to_english_project_name(korean_name: str) -> str:
    """Convert Korean project name to English-friendly name for MWB file."""
    from app.services.spec_gen_service import korean_to_english_name

    # spec_generator의 함수 사용
    result = korean_to_english_name(korean_name)

    # 날짜 부분 제거 (예: _20260126_123617)
    result = re.sub(r'_\d{8}_\d{6}$', '', result)

    # 빈 결과면 기본값
    if not result:
        result = 'project_erd'

    return result
