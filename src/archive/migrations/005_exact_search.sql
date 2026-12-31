-- Search by meaning compares the question with every vector it may see: exact, and always right about the filters.
-- That takes a fraction of a second for tens of thousands of vectors, so the approximate index only cost space.
DROP INDEX message_embedding_nearest;
