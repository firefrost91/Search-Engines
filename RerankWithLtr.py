"""
Access and manage a feature-based learning-to-rank (Ltr) reranker.
"""

# Copyright (c) 2026, Carnegie Mellon University.  All Rights Reserved.

import math
import os
import subprocess
from collections import defaultdict

import PyLu                         # Used to access RankLib
import Util                         # Used to read and write files

from Idx import Idx
from QryParser import QryParser     # Parse queries


# Path to the RankLib JAR (relative to this file's directory)
_DIR = os.path.dirname(os.path.abspath(__file__))
_RANKLIB_JAR = os.path.join(_DIR, 'LIB_DIR', 'RankLib-2.17d.jar')


class RerankWithLtr:
    """
    Access and manage a feature-based learning-to-rank (Ltr) reranker.

    Supports 16 standard features:
      f1:  Spam score (Waterloo)
      f2:  URL depth (slashes after domain)
      f3:  Wikipedia indicator (1 if URL contains 'wikipedia')
      f4:  PageRank
      f5:  BM25, body field
      f6:  BM25, title field
      f7:  BM25, url field
      f8:  BM25, inlink field
      f9:  QL (Dirichlet), body field
      f10: QL (Dirichlet), title field
      f11: QL (Dirichlet), url field
      f12: QL (Dirichlet), inlink field
      f13: Term overlap, body field
      f14: Term overlap, title field
      f15: Term overlap, url field
      f16: Term overlap, inlink field

    And 4 custom features:
      f17: BM25, keywords field
      f18: QL (Dirichlet), keywords field
      f19: Term overlap, keywords field
      f20: Query-term frequency density, body field
             = sum_t tf(t,d) / doc_len  for query terms t found in doc
             (measures how focused the document content is on the query
              without Dirichlet smoothing, distinct from f9)
    """

    # -------------- Methods (alphabetical) ---------------- #

    def __init__(self, parameters):

        # Store the parameters for the LTR reranker
        self._params = parameters

        # Feature set: which feature ids to compute (default: all 1-20)
        feature_str = parameters.get(
            'ltr:features', ','.join(str(i) for i in range(1, 21)))
        self._feature_set = set(
            int(f.strip()) for f in feature_str.split(',') if f.strip())

        # BM25 parameters for feature computation
        self._k1 = float(parameters.get('ltr:BM25:k1',
                         parameters.get('ltr:BM25:k_1', 1.2)))
        self._b  = float(parameters.get('ltr:BM25:b', 0.75))

        # Dirichlet mu for QL features
        self._mu = float(parameters.get('ltr:QL:mu', 2500.0))

        # Rerank depth
        self._rerank_depth = int(parameters.get('rerankDepth', 100))

        # File paths
        self._train_qry_file    = parameters.get('ltr:trainingQueryFile')
        self._train_qrels_file  = parameters.get('ltr:trainingQrelsFile')
        self._train_fv_file     = parameters.get('ltr:trainingFeatureVectorsFile')
        self._train_rank_file   = parameters.get('ltr:trainingInitialRankingsFile')
        self._test_fv_file      = parameters.get('ltr:testingFeatureVectorsFile')
        self._test_scores_file  = parameters.get('ltr:testingDocumentScoresFile')
        self._model_file        = parameters.get('ltr:modelFile')

        # Toolkit: 'RankLib' or 'SVMRank'
        self._toolkit    = parameters.get('ltr:toolkit', 'RankLib').lower()
        self._alg_id     = int(parameters.get('ltr:algorithmId', 4))   # 4=CoordAscent

        # SVMRank paths / parameters
        self._svm_learn    = parameters.get('ltr:svmRankLearnPath')
        self._svm_classify = parameters.get('ltr:svmRankClassifyPath')
        self._svm_c        = float(parameters.get('ltr:svmRankParamC', 0.001))

        # Cached per-field collection statistics (populated on demand)
        self._field_stats = {}

        # Train a model during initialization
        self._train()


    # ---- Collection statistics ------------------------------------------ #

    def _get_field_stats(self, field):
        """Return cached collection statistics for a field."""
        if field not in self._field_stats:
            doc_count = float(Idx.getDocCount(field))
            sum_len   = float(Idx.getSumOfFieldLengths(field))
            avg_len   = (sum_len / doc_count) if doc_count > 0 else 1.0
            if avg_len <= 0:
                avg_len = 1.0
            self._field_stats[field] = {
                'N':         float(Idx.getNumDocs()),
                'doc_count': doc_count,
                'sum_len':   sum_len,
                'avg_len':   avg_len,
            }
        return self._field_stats[field]


    # ---- Individual scoring functions ------------------------------------ #

    def _bm25_score(self, query_terms, docid, field):
        """
        BM25 score for a (query, document, field) triple.
        score = sum_t IDF(t) * tf*(k1+1) / (tf + k1*(1-b + b*dl/avgdl))
        IDF(t) = log((N - df + 0.5)/(df + 0.5) + 1)
        """
        try:
            doc_len = float(Idx.getFieldLength(field, docid))
        except Exception:
            return 0.0
        if doc_len == 0.0:
            return 0.0

        stats   = self._get_field_stats(field)
        N       = stats['N']
        avg_len = stats['avg_len']
        k1, b   = self._k1, self._b

        # Get term vector once for the field
        try:
            tv = Idx.getTermVector(docid, field)
        except Exception:
            return 0.0
        if tv is None or tv.stemsLength() == 0:
            return 0.0

        score = 0.0
        for term in query_terms:
            try:
                df = float(Idx.getDocFreq(field, term))
                if df <= 0.0:
                    continue
                stem_idx = tv.indexOfStem(term)
                if stem_idx < 0:
                    continue
                tf = float(tv.stemFreq(stem_idx))
                if tf <= 0.0:
                    continue
                idf  = math.log((N - df + 0.5) / (df + 0.5) + 1.0)
                norm = 1.0 - b + b * (doc_len / avg_len)
                score += idf * (tf * (k1 + 1.0)) / (tf + k1 * norm)
            except Exception:
                continue
        return score


    def _ql_score(self, query_terms, docid, field):
        """
        Query-likelihood score with Dirichlet smoothing.
        score = sum_t log( (tf(t,d) + mu*P(t|C)) / (|d| + mu) )
        P(t|C) = ctf(t) / sum_of_field_lengths
        """
        try:
            doc_len = float(Idx.getFieldLength(field, docid))
        except Exception:
            return 0.0

        stats   = self._get_field_stats(field)
        sum_len = stats['sum_len']
        mu      = self._mu

        if doc_len == 0.0 or sum_len == 0.0:
            return 0.0

        try:
            tv = Idx.getTermVector(docid, field)
        except Exception:
            return 0.0
        if tv is None:
            return 0.0

        score = 0.0
        for term in query_terms:
            try:
                ctf = float(Idx.getTotalTermFreq(field, term))
                if ctf <= 0.0:
                    continue
                p_c = ctf / sum_len

                stem_idx = tv.indexOfStem(term) if tv.stemsLength() > 0 else -1
                tf = float(tv.stemFreq(stem_idx)) if stem_idx >= 0 else 0.0

                p_d = (tf + mu * p_c) / (doc_len + mu)
                if p_d > 0.0:
                    score += math.log(p_d)
            except Exception:
                continue
        return score


    def _term_overlap(self, query_terms, docid, field):
        """
        Fraction of unique query terms that appear in the document field.
        = |{t in query : tf(t,d,field) > 0}| / |unique query terms|
        """
        if not query_terms:
            return 0.0
        try:
            tv = Idx.getTermVector(docid, field)
            if tv is None or tv.stemsLength() == 0:
                return 0.0
            count = sum(1 for t in query_terms if tv.indexOfStem(t) >= 0)
            return count / len(query_terms)
        except Exception:
            return 0.0


    def _qtf_density(self, query_terms, docid, field):
        """
        Custom feature f20: query-term frequency density in a field.
        = sum_t tf(t,d,field) / doc_len   for query terms t in document.
        Measures how much of the document's content consists of query terms
        (raw proportional density, without Dirichlet smoothing).
        """
        try:
            doc_len = float(Idx.getFieldLength(field, docid))
            if doc_len == 0.0:
                return 0.0
            tv = Idx.getTermVector(docid, field)
            if tv is None or tv.stemsLength() == 0:
                return 0.0
            total_tf = 0.0
            for term in query_terms:
                stem_idx = tv.indexOfStem(term)
                if stem_idx >= 0:
                    total_tf += float(tv.stemFreq(stem_idx))
            return total_tf / doc_len
        except Exception:
            return 0.0


    def _get_spam_score(self, docid):
        """Return the Waterloo spam score for a document (or 0)."""
        try:
            val = Idx.getAttribute('spamScore', docid)
            if val is not None:
                return float(str(val))
        except Exception:
            pass
        return 0.0


    def _get_url_depth(self, docid):
        """Return URL depth: number of '/' characters after the domain."""
        try:
            url = Idx.getAttribute('rawUrl', docid)
            if url is not None:
                s = str(url)
                if '://' in s:
                    s = s.split('://', 1)[1]
                return float(s.count('/'))
        except Exception:
            pass
        return 0.0


    def _get_wikipedia_indicator(self, docid):
        """Return 1.0 if the document URL contains 'wikipedia', else 0.0."""
        try:
            url = Idx.getAttribute('rawUrl', docid)
            if url is not None and 'wikipedia' in str(url).lower():
                return 1.0
        except Exception:
            pass
        return 0.0


    def _get_pagerank(self, docid):
        """Return the PageRank score for a document (or 0)."""
        try:
            val = Idx.getAttribute('PageRank', docid)
            if val is not None:
                return float(str(val))
        except Exception:
            pass
        return 0.0


    # ---- Feature vector computation -------------------------------------- #

    def _compute_features(self, query_terms, docid):
        """
        Compute all active feature values for a (query, document) pair.

        Returns a dict {feature_id (int): value (float)}.
        Features that are not in self._feature_set are omitted.
        """
        fs = self._feature_set
        fv = {}

        # -- Document quality features --
        if 1 in fs:
            fv[1] = self._get_spam_score(docid)
        if 2 in fs:
            fv[2] = self._get_url_depth(docid)
        if 3 in fs:
            fv[3] = self._get_wikipedia_indicator(docid)
        if 4 in fs:
            fv[4] = self._get_pagerank(docid)

        # -- BM25 features (body, title, url, inlink) --
        if 5 in fs:
            fv[5]  = self._bm25_score(query_terms, docid, 'body')
        if 6 in fs:
            fv[6]  = self._bm25_score(query_terms, docid, 'title')
        if 7 in fs:
            fv[7]  = self._bm25_score(query_terms, docid, 'url')
        if 8 in fs:
            fv[8]  = self._bm25_score(query_terms, docid, 'inlink')

        # -- QL features (body, title, url, inlink) --
        if 9 in fs:
            fv[9]  = self._ql_score(query_terms, docid, 'body')
        if 10 in fs:
            fv[10] = self._ql_score(query_terms, docid, 'title')
        if 11 in fs:
            fv[11] = self._ql_score(query_terms, docid, 'url')
        if 12 in fs:
            fv[12] = self._ql_score(query_terms, docid, 'inlink')

        # -- Term overlap features (body, title, url, inlink) --
        if 13 in fs:
            fv[13] = self._term_overlap(query_terms, docid, 'body')
        if 14 in fs:
            fv[14] = self._term_overlap(query_terms, docid, 'title')
        if 15 in fs:
            fv[15] = self._term_overlap(query_terms, docid, 'url')
        if 16 in fs:
            fv[16] = self._term_overlap(query_terms, docid, 'inlink')

        # -- Custom features --
        if 17 in fs:
            fv[17] = self._bm25_score(query_terms, docid, 'keywords')
        if 18 in fs:
            fv[18] = self._ql_score(query_terms, docid, 'keywords')
        if 19 in fs:
            fv[19] = self._term_overlap(query_terms, docid, 'keywords')
        if 20 in fs:
            fv[20] = self._qtf_density(query_terms, docid, 'body')

        return fv


    # ---- Feature normalization ------------------------------------------- #

    def _normalize_features(self, fv_data):
        """
        Normalize feature vectors per query using min-max normalization.
        All values are scaled to [0, 1] within each query group.

        fv_data: {qid: [(rel, ext_docid, {fid: val}), ...]}
        Modifies fv_data in place.
        """
        for qid, entries in fv_data.items():
            if not entries:
                continue

            # Gather all feature ids present in this query group
            all_fids = set()
            for _, _, fv in entries:
                all_fids.update(fv.keys())

            for fid in all_fids:
                vals = [fv.get(fid, 0.0) for _, _, fv in entries]
                fmin = min(vals)
                fmax = max(vals)
                rng  = fmax - fmin
                for _, _, fv in entries:
                    v = fv.get(fid, 0.0)
                    fv[fid] = (v - fmin) / rng if rng > 0.0 else 0.0


    # ---- Feature file I/O ----------------------------------------------- #

    def _write_feature_vectors(self, fv_data, path):
        """
        Write feature vectors to a file in RankLib/SVMRank format.

        fv_data: {qid: [(rel, ext_docid, {fid: val}), ...]}
        Each line: <rel> qid:<qid> <fid>:<val> ... # <ext_docid>
        """
        lines = []
        for qid in sorted(fv_data.keys(), key=lambda x: (int(x)
                                                           if x.isdigit()
                                                           else x)):
            for rel, ext_docid, fv in fv_data[qid]:
                feat_str = ' '.join(
                    f'{fid}:{fv[fid]:.6f}'
                    for fid in sorted(fv.keys())
                )
                lines.append(f'{rel} qid:{qid} {feat_str} # {ext_docid}')
        Util.file_write_strings(path, lines)


    # ---- Initial ranking for training data ------------------------------- #

    def _get_training_rankings(self, train_queries):
        """
        Return initial BM25 rankings for training queries.

        If ltr:trainingInitialRankingsFile is specified in the parameters,
        read rankings from that file.  Otherwise generate them on the fly
        with BM25 (k1, b as configured for feature computation).

        Returns {qid: [(score, ext_docid), ...]}
        """
        if self._train_rank_file:
            print(f'  LTR: reading training rankings from {self._train_rank_file}')
            return Util.read_rankings(self._train_rank_file,
                                      max_rank=self._rerank_depth)

        from Ranking import Ranking
        from RetrievalModelBM25 import RetrievalModelBM25

        print('  LTR: generating BM25 training rankings on the fly')
        model = RetrievalModelBM25({'BM25:k_1': self._k1, 'BM25:b': self._b})
        rankings = {}

        for qid, qstring in train_queries.items():
            print(f'    {qid}: {qstring}', flush=True)
            try:
                wrapped = f'{model.defaultQrySop}({qstring})'
                q = QryParser.getQuery(wrapped)
                q.initialize(model)
                ranking = Ranking(self._rerank_depth)
                seen = set()
                while q.docIteratorHasMatch(model):
                    docid = q.docIteratorGetMatch()
                    if docid not in seen:
                        seen.add(docid)
                        ranking.add(docid, q.getScore(model))
                    q.docIteratorAdvancePast(docid)
                rankings[qid] = ranking.get_ranking()
            except Exception as e:
                print(f'    Warning: failed to rank qid {qid}: {e}')
                rankings[qid] = []

        return rankings


    # ---- Model training -------------------------------------------------- #

    def _train(self):
        """
        Train the LTR model:
        1. Read training queries and qrels.
        2. Obtain initial rankings for each training query.
        3. Extract and normalize feature vectors.
        4. Write vectors to the training feature file.
        5. Call the learning toolkit to train a model.
        """
        if not all([self._train_qry_file, self._train_qrels_file,
                    self._train_fv_file, self._model_file]):
            print('Warning: LTR training parameters incomplete; skipping training.')
            return

        # 1. Read training queries
        train_queries = Util.read_queries(self._train_qry_file)
        print(f'  LTR: loaded {len(train_queries)} training queries')

        # 2. Read qrels: {qid: {ext_docid: relevance_label}}
        qrels = defaultdict(dict)
        for entry in (Util.read_qrels(self._train_qrels_file) or []):
            if len(entry) >= 4:
                qid, _, docid, rel = entry[0], entry[1], entry[2], entry[3]
                qrels[qid][docid] = int(rel)
        print(f'  LTR: loaded qrels for {len(qrels)} queries')

        # 3. Get initial rankings
        train_rankings = self._get_training_rankings(train_queries)

        # 4. Extract feature vectors
        fv_data = {}
        for qid, qstring in train_queries.items():
            ranking = train_rankings.get(qid, [])
            if not ranking:
                continue

            query_terms = QryParser.tokenizeString(qstring)
            if not query_terms:
                continue

            fv_data[qid] = []
            for _score, ext_docid in ranking[:self._rerank_depth]:
                try:
                    docid = Idx.getInternalDocid(ext_docid)
                except Exception:
                    continue
                rel = qrels.get(qid, {}).get(ext_docid, 0)
                fv  = self._compute_features(query_terms, docid)
                fv_data[qid].append((rel, ext_docid, fv))

        if not fv_data:
            print('Warning: No training feature vectors generated.')
            return

        # 5. Normalize per query
        self._normalize_features(fv_data)

        # 6. Write to file
        self._write_feature_vectors(fv_data, self._train_fv_file)
        print(f'  LTR: wrote training feature vectors to {self._train_fv_file}')

        # 7. Train model
        if self._toolkit in ('ranklib', 'rr'):
            self._call_ranklib_train()
        elif self._toolkit == 'svmrank':
            self._call_svmrank_train()
        else:
            raise Exception(f'Unknown ltr:toolkit: {self._toolkit}')


    def _call_ranklib_train(self):
        """Train a RankLib model via subprocess."""
        cmd = [
            'java', '-jar', _RANKLIB_JAR,
            '-train',    self._train_fv_file,
            '-ranker',   str(self._alg_id),
            '-metric2t', 'NDCG@20',
            '-metric2T', 'NDCG@20',
            '-save',     self._model_file,
        ]
        print(f'  LTR: training RankLib model (ranker={self._alg_id})')
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            print(f'RankLib training stderr:\n{result.stderr}')
            raise Exception('RankLib training failed.')
        print(f'  LTR: model saved to {self._model_file}')


    def _call_svmrank_train(self):
        """Train an SVMRank model via subprocess."""
        if not self._svm_learn:
            raise Exception('ltr:svmRankLearnPath not specified.')
        cmd = [
            self._svm_learn,
            '-c', str(self._svm_c),
            self._train_fv_file,
            self._model_file,
        ]
        print(f'  LTR: training SVMRank model (C={self._svm_c})')
        subprocess.run(cmd, check=True)
        print(f'  LTR: model saved to {self._model_file}')


    # ---- Reranking -------------------------------------------------------- #

    def rerank(self, batch):
        """
        Update the results for a set of queries with new scores.

        batch: A dict of {qid: {'qstring': qstring,
                                'ranking': [(score, externalId) ...]}
                          ... }
        """

        # 1. Extract feature vectors for test documents
        fv_data   = {}
        doc_order = {}  # {qid: [ext_docid, ...]} preserving input order

        for qid, info in batch.items():
            qstring     = info['qstring']
            ranking     = info['ranking']
            query_terms = QryParser.tokenizeString(qstring)

            fv_data[qid]   = []
            doc_order[qid] = []

            for _score, ext_docid in ranking:
                try:
                    docid = Idx.getInternalDocid(ext_docid)
                except Exception:
                    continue
                doc_order[qid].append(ext_docid)
                fv = self._compute_features(query_terms, docid)
                fv_data[qid].append((0, ext_docid, fv))   # rel=0 for test

        # 2. Normalize features per query
        self._normalize_features(fv_data)

        # 3. Write test feature vectors
        if not self._test_fv_file:
            raise Exception('ltr:testingFeatureVectorsFile not specified.')
        self._write_feature_vectors(fv_data, self._test_fv_file)

        # 4. Score with the trained model
        if not self._test_scores_file:
            raise Exception('ltr:testingDocumentScoresFile not specified.')

        if self._toolkit in ('ranklib', 'rr'):
            self._call_ranklib_score()
        elif self._toolkit == 'svmrank':
            self._call_svmrank_score()
        else:
            raise Exception(f'Unknown ltr:toolkit: {self._toolkit}')

        # 5. Read scores and rebuild rankings
        scores = self._read_scores(self._test_scores_file)
        results = self._build_new_rankings(batch, fv_data, scores)

        return results


    def _call_ranklib_score(self):
        """Score documents using the trained RankLib model."""
        cmd = [
            'java', '-jar', _RANKLIB_JAR,
            '-load',  self._model_file,
            '-rank',  self._test_fv_file,
            '-score', self._test_scores_file,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            print(f'RankLib scoring stderr:\n{result.stderr}')
            raise Exception('RankLib scoring failed.')


    def _call_svmrank_score(self):
        """Score documents using the trained SVMRank model."""
        if not self._svm_classify:
            raise Exception('ltr:svmRankClassifyPath not specified.')
        cmd = [
            self._svm_classify,
            self._test_fv_file,
            self._model_file,
            self._test_scores_file,
        ]
        subprocess.run(cmd, check=True)


    def _read_scores(self, path):
        """
        Read a RankLib or SVMRank score file.

        RankLib format:  qid<tab>rank<tab>score  (one line per doc)
        SVMRank format:  score                   (one line per doc)

        Returns a list of floats in file order.
        """
        lines  = Util.file_read_strings(path) or []
        scores = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            try:
                if len(parts) >= 3:
                    # RankLib: qid  rank  score
                    scores.append(float(parts[2]))
                else:
                    # SVMRank: score
                    scores.append(float(parts[0]))
            except (ValueError, IndexError):
                scores.append(0.0)
        return scores


    def _build_new_rankings(self, batch, fv_data, scores):
        """
        Replace each query's ranking with a new one derived from model scores.

        batch:    original batch dict (updated in place)
        fv_data:  {qid: [(rel, ext_docid, fv), ...]} in the same order
                  as lines were written to the score file
        scores:   flat list of model scores in file order
        """
        score_idx = 0

        for qid in fv_data:
            if qid not in batch:
                continue

            new_ranking = []
            for _rel, ext_docid, _fv in fv_data[qid]:
                s = scores[score_idx] if score_idx < len(scores) else 0.0
                score_idx += 1
                new_ranking.append((s, ext_docid))

            # Sort descending by model score
            new_ranking.sort(key=lambda x: -x[0])
            batch[qid]['ranking'] = new_ranking

        return batch
