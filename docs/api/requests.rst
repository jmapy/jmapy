Requests and responses
======================

Data types and methods
----------------------

.. automodule:: jmapy.orm
   :members: DataType, Reference, NullReference, ListReference, NullListReference,
      DictReference, NullDictReference, ResponseType,
      GettableData, GetResponse, SettableData, SetResponse, SetError,
      QueryableData, QueryResponse, ChangableData, ChangesResponse,
      QueryChangableData, QueryChangesResponse, CopyableData, CopyResponse

.. automodule:: jmapy.orm.base
   :members: MethodChain, MethodCall, PatchPath
   :no-index-entry:

.. automodule:: jmapy.orm.query_changes
   :members: AddedItem
   :no-index-entry:

Filters and sorting
-------------------

.. automodule:: jmapy.orm.filtering
   :members: and_, or_, not_, FilterCondition, FilterOperator, Comparator

Responses
---------

.. automodule:: jmapy.response
   :members: Response
