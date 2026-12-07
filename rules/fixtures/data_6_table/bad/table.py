import sqlalchemy as sa
from sqlalchemy import Table as T

metadata = sa.MetaData()
jobs = sa.Table("jobs", metadata, sa.Column("id", sa.Integer, primary_key=True))  # expect: DATA-6/table
runs = T("runs", metadata)  # expect: DATA-6/table
