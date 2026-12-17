# Learning Notes

Record verified reference-paper observations and their sources. Learn the substantive elements,
organization, and explanatory functions of high-quality research papers to inform our
manuscript.

Preserve actual reference practices and differences. Treat counts, proportions, and presentation
choices as learning context rather than mandatory requirements. Record venue length limits
separately as binding submission requirements.

Template rows are illustrative learning prompts, not assumed reference facts. Adjust them
according to the verified content of the selected papers.

## Source Register

| ID | Paper | URLs | PDF Path | Selected Reason |
| --- | --- | --- | --- | --- |
| V1 | <...> | <...> | `problems/<problem_id>/paper/learning/venue/<filename>.pdf` | <Latest accepted edition, relevance, PDF text and metadata verified> |
| V2 | <...> | <...> | `problems/<problem_id>/paper/learning/venue/<filename>.pdf` | <Latest accepted edition, relevance, PDF text and metadata verified> |
| V3 | <...> | <...> | `problems/<problem_id>/paper/learning/venue/<filename>.pdf` | <Latest accepted edition, relevance, PDF text and metadata verified> |
| V4 | <...> | <...> | `problems/<problem_id>/paper/learning/venue/<filename>.pdf` | <Latest accepted edition, relevance, PDF text and metadata verified> |
| V5 | <...> | <...> | `problems/<problem_id>/paper/learning/venue/<filename>.pdf` | <Latest accepted edition, relevance, PDF text and metadata verified> |
| D1 | <...> | <...> | `problems/<problem_id>/paper/learning/domain/<filename>.pdf` | <Importance, relevance, PDF text and metadata verified> |
| D2 | <...> | <...> | `problems/<problem_id>/paper/learning/domain/<filename>.pdf` | <Importance, relevance, PDF text and metadata verified> |
| D3 | <...> | <...> | `problems/<problem_id>/paper/learning/domain/<filename>.pdf` | <Importance, relevance, PDF text and metadata verified> |
| D4 | <...> | <...> | `problems/<problem_id>/paper/learning/domain/<filename>.pdf` | <Importance, relevance, PDF text and metadata verified> |
| D5 | <...> | <...> | `problems/<problem_id>/paper/learning/domain/<filename>.pdf` | <Importance, relevance, PDF text and metadata verified> |

## Overall

| Element | Function | Sources |
| --- | --- | --- |
| Introduction | Establish the research problem, motivate its importance, and introduce the central idea and contributions. | <Reference IDs and Introduction locations> |
| Related Work | Position the research within existing literature and identify the gap being addressed. | <Reference IDs and Related Work locations> |
| Method | Formulate the problem and explain the proposed approach, its components, and implementation. | <Reference IDs and Method locations> |
| Experiments | Establish the evaluation setting, present empirical comparisons and analyses, and interpret the findings. | <Reference IDs and Experiments locations> |
| Conclusion | Summarize supported findings, limitations, and implications. | <Reference IDs and Conclusion locations> |
| References | List cited works and learn bibliography placement relative to the main text, appendix, and checklist (if present). | <Official submission requirements, reference IDs, and bibliography page locations> |
| Appendix | Provide supplementary implementation details, experimental evidence, or derivations. | <Reference IDs and Appendix locations> |

## Manuscript Presentation

### Length and Space Allocation

For each venue paper, measure Introduction, Related Work, Method, Experimental Setup,
Results/Analysis, and Conclusion as applicable, preserving the paper's actual section names
and merged sections. Use approximate PDF pages to one decimal place for longer sections;
short sections such as Conclusion may use visible PDF body-text lines. Cite page/column
locations and state whether page estimates include figures and tables; do not count LaTeX
source lines or headers/footers.

| Reference | Main-Text Length | Venue Limit | Section Allocation | Sources |
| --- | --- | --- | --- | --- |
| V1 | <Pages, excluding references and appendix> | <Maximum permitted main-text pages> | <Actual section names and lengths: Introduction x.x pages; Related Work x.x pages; Method x.x pages; Setup x.x pages; Results/Analysis x.x pages; Conclusion n PDF text lines> | <Verified pages and venue requirements> |
| V2 | <...> | <...> | <...> | <...> |
| V3 | <...> | <...> | <...> | <...> |
| V4 | <...> | <...> | <...> | <...> |
| V5 | <...> | <...> | <...> | <...> |

### Reference Counts

Record the number of bibliography entries for each paper in the Source Register, counting each
entry once rather than counting in-text citation occurrences. State whether the count includes
appendix or supplementary bibliographies. These verified counts establish the citation scale for our
manuscript. During overall drafting and review, the total number of distinct cited works must
be close to the learned reference-paper counts; narrow scope does not justify reducing it.

| Reference | Bibliography Entry Count | Counting Scope | Sources |
| --- | --- | --- | --- |
| <Reference ID; one row per registered paper> | <Verified total number of bibliography entries> | <Main bibliography; note any appendix or supplementary bibliographies included> | <Reference ID, bibliography pages, and verification location> |

### Presentation Practices

| Element | Function | Sources |
| --- | --- | --- |
| Figures and tables across sections | Learn how visual elements are distributed across the manuscript and support motivation, methodology, and empirical evidence. | <Reference IDs, figure/table IDs, and pages> |
| Mathematical formulations and algorithms | Learn where formal definitions, derivations, objectives, and procedures appear and how they support technical explanations. | <Reference IDs, equation/algorithm IDs, and section locations> |
| Content depth and space utilization | Learn how accepted papers use available space for substantive explanations, methodological details, and experimental analysis. | <Reference IDs and page/section locations> |

## Section: Introduction

| Element | Function | Sources |
| --- | --- | --- |
| Figures: count and purpose | <Section-level figure counts, IDs, arrangement, and explanatory functions for each reference; counts provide context only> | <Reference IDs, figure IDs, and pages> |
| Introduce the research setting and problem | Establish the research context, define the problem, and explain its importance. | <Reference IDs and section/paragraph locations> |
| Explain limitations of existing approaches | Identify unresolved limitations or gaps that motivate the research. | <Reference IDs and section/paragraph locations> |
| Introduce the central idea | Explain the proposed direction and how it addresses the identified problem. | <Reference IDs and section/paragraph locations> |
| Visually illustrate the problem and central idea | Explain the motivation, problem setting, or core idea through figures that complement the prose. | <Reference IDs and figure/caption locations> |
| Summarize the contributions | State the principal contributions and connect them to the proposed method and supporting evidence. | <Reference IDs and section/paragraph locations> |

## Section: Method

| Element | Function | Sources |
| --- | --- | --- |
| Figures: count and purpose | <Section-level figure counts, IDs, arrangement, and explanatory functions for each reference; counts provide context only> | <Reference IDs, figure IDs, and pages> |
| Define the task, inputs, and outputs | Establish the problem formulation, assumptions, and notation needed to understand the method. | <Reference IDs and section/equation locations> |
| Introduce the complete method | Explain the overall approach and its main components before presenting technical details. | <Reference IDs and subsection locations> |
| Present a method overview figure | Illustrate the complete architecture, component relationships, and data or execution flow. | <Reference IDs and figure/caption locations> |
| Explain components and their relationships | Describe the key mechanisms, component interactions, and execution or information flow. | <Reference IDs and subsection/equation locations> |
| Mathematical formulations: structure and purpose | Learn how equations formalize the problem, define mechanisms and objectives, and connect components, including notation, sequencing, derivations, and accompanying explanations. | <Reference IDs, equation numbers, and subsection locations> |
| Explain objectives and execution procedures | Connect the components into a complete training, inference, or execution process, using equations or algorithms where appropriate. | <Reference IDs and objective/algorithm/subsection locations> |

## Section: Experiments

| Element | Function | Sources |
| --- | --- | --- |
| Figures: count and purpose | <Section-level figure counts, IDs, arrangement, and explanatory functions for each reference; counts provide context only> | <Reference IDs, figure IDs, and pages> |
| Tables: count and purpose | <Section-level table counts, IDs, arrangement, and explanatory functions for each reference; counts provide context only> | <Reference IDs, table IDs, and pages> |
| Introduce datasets, baselines, and metrics in Setup | Establish the evaluation setting, comparison methods, and performance measures. | <Reference IDs and Setup subsection locations> |
| Describe the experimental protocol | Explain data splits, training or evaluation settings, and controls needed for fair and reproducible comparisons. | <Reference IDs and protocol/subsection locations> |
| Present main comparisons with baselines | Establish the principal empirical findings through appropriate result tables or figures. | <Reference IDs and subsection/table/figure locations> |
| Present ablation results | Analyze the contributions of individual components and design choices through controlled comparisons. | <Reference IDs and subsection/table/figure locations> |
| Use figures to explain trends and supporting findings | Illustrate performance trends, sensitivity, component effects, efficiency, or trade-offs. | <Reference IDs and figure/caption locations> |
| Interpret findings and limitations | Explain how the results answer the research questions, what conclusions they support, and what limitations remain. | <Reference IDs and analysis/subsection locations> |
